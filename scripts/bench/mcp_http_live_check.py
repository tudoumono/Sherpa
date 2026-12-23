#!/usr/bin/env python3
"""本物の Codex CLI と道具の HTTP の窓口（sherpa/mcp_http/）の通しの確かめ（実 API は一切呼ばない）。

`scripts/dev/codex_compat.py` と同じ 127.0.0.1 の偽の Responses API を、Codex が渡す tools の一覧から Slouch の道具を見つけて
function_call を返し、その出力を受けてから文字の回答を返す偽のモデルに広げ、Slouch の本番の Codex 実行経路を 1 ターンずつ走らせる。
窓口は仮想環境（`.venv-mcp` があればそれ・無ければ `scripts/run-mcp.sh` と同じ `.venv`）の Python で別のプロセスとして起こし、鍵の表はこの確かめ専用の PostgreSQL のデータベースに置く。
確かめる項目は `main` の checks を参照。NG があれば終了コード 1。
設計: docs/design/codex.md「MCP の道具」

実行: `make mcp-http-live`（準備: 127.0.0.1:5432 の開発用 PostgreSQL）
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

from scripts.dev import codex_compat as cc   # noqa: E402  (偽の接続先・CheckResult・https ゲートの一時解除を共有する)

LIVE_DB = "sherpa_mcp_live"


def _window_python() -> Path:
    """窓口を起こす Python。`.venv-mcp` があればそれ、無ければ `scripts/run-mcp.sh` と同じ（`SHERPA_VENV`・既定 `.venv`）。"""
    own = ROOT / ".venv-mcp" / "bin" / "python"
    if own.exists():
        return own
    return Path(os.environ.get("SHERPA_VENV") or ROOT / ".venv") / "bin" / "python"


WINDOW_PYTHON = _window_python()
_MCP_NAMESPACE = "mcp__sherpa"
_SEARCH_TOOL = "ripgrep_search"
_SHELL_TOOLS = ("exec_command", "shell_command", "shell")
_WINDOW_START_SEC = 40.0
_HEADER_LOG = "headers.jsonl"
_CALL_LOG = "calls.jsonl"
_USER = "mcp-http-live"
_REAL_BASE_URL = "https://api.openai.com/v1"
_REAL_WORD = "BILLGEN"   # fixtures/corpus/v1 の設計書・運用手順・ソース・JCL に出る語
_REAL_FILES = ("請求機能設計書.md", "締めバッチ運用手順.md", "BILLGEN.cbl", "NIGHTLY.jcl")
_PERSONAL_WORD = "ソラマメ七号"   # 個人ファイルの確かめ用の架空の語
_PERSONAL_FILE = "架空の買い物メモ.txt"
_OTHER_USER = "mcp-http-live-other"
_OTHER_FILE = "別人のメモ.txt"
_OTHER_MARK = "別人だけの印"
_PARALLEL_QUERIES = ("請求書", "BILLGEN", "TAX-CPY")


# ---------------------------------------------------------------------------
# 偽のモデル（tools の一覧から道具を見つけて function_call を返し、出力を受けて回答する）
# ---------------------------------------------------------------------------

@dataclass
class _Step:
    kind: str   # "mcp"（Slouch の道具）か "shell"
    arguments: dict | None = None
    command: str = ""
    name: str = _SEARCH_TOOL
    parallel: list[dict] | None = None   # 1 回の応答で同じ道具を並べて呼ぶときの引数の並び

    @property
    def width(self) -> int:
        return len(self.parallel) if self.parallel else 1


def _step_at(steps: list[_Step], outputs: int) -> _Step | None:
    """受け取った出力の数から、次に返す台本の段を探す（並べて呼んだ段は出力をその数だけ数える）。"""
    done = 0
    for step in steps:
        if done == outputs:
            return step
        done += step.width
    return None


@dataclass
class _ModelState:
    steps: list[_Step]
    lock: threading.Lock = field(default_factory=threading.Lock)
    requests: int = 0
    tool_names: list[tuple[str | None, str]] = field(default_factory=list)
    outputs: dict[int, str] = field(default_factory=dict)   # 何番目の呼び出しの出力か → 出力の本文
    failures: list[str] = field(default_factory=list)


def _flat_tools(tools: list) -> list[tuple[str | None, dict]]:
    flat = []
    for t in tools or []:
        if isinstance(t, dict) and t.get("type") == "namespace":
            flat += [(t.get("name"), s) for s in t.get("tools", []) if isinstance(s, dict)]
        elif isinstance(t, dict):
            flat.append((None, t))
    return flat


def _output_text(item: dict) -> str:
    out = item.get("output")
    if isinstance(out, str):
        return out
    if isinstance(out, list):
        return "\n".join(str(p.get("text", "")) for p in out if isinstance(p, dict))
    return json.dumps(out, ensure_ascii=False)


def _build_calls(step: _Step, tools: list[tuple[str | None, dict]], state: _ModelState) -> list[dict]:
    """Codex が要求に載せた tools の一覧から道具を探して function_call の item を作る。見つからなければ空。"""
    if step.kind == "mcp":
        spec = next(((ns, s) for ns, s in tools if ns == _MCP_NAMESPACE and s.get("name") == step.name), None)
        if spec is None:
            state.failures.append(f"tools の一覧に {_MCP_NAMESPACE}.{step.name} がありません")
            return []
        ns, s = spec
        items = [{"type": "function_call", "namespace": ns, "name": s["name"],
                  "arguments": json.dumps(args or {}, ensure_ascii=False)}
                 for args in (step.parallel or [step.arguments])]
    else:
        spec = next(((ns, s) for name in _SHELL_TOOLS for ns, s in tools if ns is None and s.get("name") == name), None)
        if spec is None:
            state.failures.append("tools の一覧にシェルの道具がありません")
            return []
        _, s = spec
        props = (s.get("parameters") or {}).get("properties") or {}
        key = "cmd" if "cmd" in props else "command"
        items = [{"type": "function_call", "name": s["name"], "arguments": json.dumps({key: step.command})}]
    for item in items:
        item.update({"id": f"fc_{uuid.uuid4().hex[:24]}", "call_id": f"call_{uuid.uuid4().hex[:24]}",
                     "status": "completed"})
    return items


def _make_model_handler(state: _ModelState, final_text: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {}
            items = [i for i in (body.get("input") or []) if isinstance(i, dict)]
            outputs = [i for i in items if i.get("type") == "function_call_output"]
            with state.lock:
                state.requests += 1
                for n, out in enumerate(outputs):
                    state.outputs[n] = _output_text(out)
                if not state.tool_names:
                    state.tool_names = [(ns, s.get("name", "")) for ns, s in _flat_tools(body.get("tools"))]
                step = _step_at(state.steps, len(outputs))
                calls = _build_calls(step, _flat_tools(body.get("tools")), state) if step is not None else []

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            def sse(event: str, data: dict) -> None:
                self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode("utf-8"))
                self.wfile.flush()

            base = {"id": f"resp_{uuid.uuid4().hex[:24]}", "object": "response", "model": body.get("model"),
                    "status": "in_progress", "output": []}
            usage = {"input_tokens": 12, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 6,
                     "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 18}
            sse("response.created", {"type": "response.created", "response": base})
            if calls:
                for n, call in enumerate(calls):
                    sse("response.output_item.added", {"type": "response.output_item.added", "output_index": n,
                                                       "item": dict(call, status="in_progress")})
                    sse("response.output_item.done", {"type": "response.output_item.done", "output_index": n,
                                                      "item": call})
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
                done_item = {"id": item_id, "type": "message", "status": "completed", "role": "assistant",
                             "content": [{"type": "output_text", "text": final_text, "annotations": []}]}
                sse("response.output_item.done", {"type": "response.output_item.done", "output_index": 0,
                                                  "item": done_item})
                done_items = [done_item]
            sse("response.completed", {"type": "response.completed",
                                       "response": dict(base, status="completed", output=done_items, usage=usage)})

    return Handler


class ScriptedEndpoint(cc.FakeEndpoint):
    """`FakeEndpoint` と同じ 127.0.0.1 の 1 ポートの偽の接続先。応答だけ台本（steps）どおりの偽のモデルにする。"""

    def __init__(self, steps: list[_Step]):
        fake_state = cc._FakeState()
        fake_state.json_answer = True
        self.model = _ModelState(steps)
        self.state = fake_state
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_model_handler(self.model, cc._headline_payload(fake_state)))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/openai/v1"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)


# ---------------------------------------------------------------------------
# 窓口のプロセスと専用のデータベース
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _live_dsn() -> str:
    return "host={h} port=5432 dbname={d} user={u} password={pw}".format(
        h="127.0.0.1", d=LIVE_DB, u=os.environ.get("PGUSER", "sherpa"),
        pw=os.environ.get("PGPASSWORD") or os.environ.get("POSTGRES_PASSWORD") or "sherpa_dev")


def _ensure_live_db() -> None:
    """専用のデータベースを（無ければ）作る。ほかのデータベースには触らない。"""
    import psycopg
    admin = _live_dsn().replace(f"dbname={LIVE_DB}", "dbname=postgres")
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as c:
        if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (LIVE_DB,)).fetchone():
            c.execute(f'CREATE DATABASE "{LIVE_DB}"')


class _RecordHeaders:
    """窓口の ASGI アプリを包み、届いた要求のヘッダーの有無だけを記録する（鍵・セッション id の値は書かない）。
    tools/call の POST は、届いた時刻と返し終えた時刻を別の記録（`_CALL_LOG`）に書く。"""

    def __init__(self, app, path: str):
        self.app = app
        self.path = path
        self.call_path = str(Path(path).with_name(_CALL_LOG))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        row = {"method": scope["method"], "path": scope["path"],
               "bearer": h.get("authorization", "").lower().startswith("bearer "),
               "session": "mcp-session-id" in h, "attempt": h.get("x-sherpa-attempt-no")}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        seen = {"call": False}

        async def sniff():
            message = await receive()
            if message.get("type") == "http.request" and b'"tools/call"' in (message.get("body") or b""):
                seen["call"] = True
            return message

        started = time.time()
        try:
            await self.app(scope, sniff, send)
        finally:
            if seen["call"]:
                with open(self.call_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t0": started, "t1": time.time()}) + "\n")


def _serve(port: int, header_log: str) -> None:
    """`--serve`: `WINDOW_PYTHON` で窓口を起こす（`sherpa.mcp_http.__main__` と同じ構成に、ヘッダーの記録だけを足す）。"""
    import uvicorn
    from sherpa import proxy_bypass
    from sherpa.mcp_http.server import create_app
    proxy_bypass.apply()
    uvicorn.run(_RecordHeaders(create_app(port), header_log), host="127.0.0.1", port=port, workers=1,
                timeout_graceful_shutdown=10)


class Window:
    """窓口を別のプロセスとして起こす。終わりに必ず止める（子のプロセスも含めて残さない）。"""

    def __init__(self, port: int, workdir: Path):
        self.port = port
        self.header_log = workdir / _HEADER_LOG
        self.log_path = workdir / "window.log"
        self.proc: subprocess.Popen | None = None
        self.pgid = 0

    def start(self) -> str | None:
        """起こして応答を待つ。起こせなければ理由を返す。"""
        if not WINDOW_PYTHON.exists():
            return f"{WINDOW_PYTHON} がありません"
        env = dict(os.environ)
        env.pop("SHERPA_MCP_HTTP_KEY", None)
        with open(self.log_path, "wb") as log:
            self.proc = subprocess.Popen(
                [str(WINDOW_PYTHON), str(Path(__file__).resolve()), "--serve", str(self.port), str(self.header_log)],
                env=env, cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        self.pgid = self.proc.pid
        from sherpa.providers.codex.mcp_http_turn import _reachable
        deadline = time.monotonic() + _WINDOW_START_SEC
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                return f"窓口が起動直後に終わりました（終了コード {self.proc.returncode}）: {self._log_tail()}"
            if _reachable(self.port):
                return None
            time.sleep(0.3)
        return f"窓口が {_WINDOW_START_SEC:.0f} 秒以内に応答しませんでした: {self._log_tail()}"

    def _log_tail(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-400:].replace("\n", " | ")
        except OSError:
            return "(ログなし)"

    def stop(self) -> bool:
        """窓口とその子を止める。プロセスグループに何も残らなければ True。"""
        if self.proc is None:
            return True
        for sig, wait in ((signal.SIGTERM, 15.0), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(self.pgid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                try:
                    self.proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
                try:
                    os.killpg(self.pgid, 0)
                except ProcessLookupError:
                    return True
            continue
        try:
            os.killpg(self.pgid, 0)
        except ProcessLookupError:
            return True
        return False

    def header_rows(self) -> list[dict]:
        return _jsonl(self.header_log)

    def call_rows(self) -> list[dict]:
        """窓口に届いた tools/call の (届いた時刻, 返し終えた時刻)。"""
        return _jsonl(self.header_log.with_name(_CALL_LOG))


def _jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    except OSError:
        return []


# ---------------------------------------------------------------------------
# 1 ターンの実行（本番の Codex 実行経路・観測だけを差し込む）
# ---------------------------------------------------------------------------

@dataclass
class TurnRun:
    events: list
    fake: ScriptedEndpoint | None
    codex_argvs: list[list[str]]
    order: list[str]
    key: str | None
    merged: object | None


def _run_turn(steps: list[_Step], *, real: dict | None = None, personal: bool = False) -> TurnRun:
    """`CodexProvider.run` を偽のモデルへ向けて 1 ターン走らせる。`personal` は個人ファイルの参照を入れたターン。
    鍵の発行・閉じる口・無効化・呼び出しの記録のまとめの順は、呼び出しを包んで記録する（鍵の値は返すだけで書かない）。"""
    from sherpa import agents as A
    from sherpa import tool_call_log
    from sherpa.providers.codex import mcp_http_turn
    from sherpa.store import conversations, mcp_keys, users

    order: list[str] = []
    seen: dict = {"key": None, "merged": None}
    codex_argvs: list[list[str]] = []
    orig_popen, orig_request = subprocess.Popen, mcp_http_turn._request
    orig_issue, orig_revoke, orig_merge = mcp_keys.issue_key, mcp_keys.revoke_key, tool_call_log.merge_call_logs

    def spy_popen(argv, *a, **kw):
        if isinstance(argv, list) and argv[:2] == ["codex", "exec"]:
            codex_argvs.append(list(argv))
        return orig_popen(argv, *a, **kw)

    def spy_request(port, method, path, headers, timeout):
        status = orig_request(port, method, path, headers, timeout)
        if method == "POST" and path == mcp_http_turn.endpoint.CLOSE_PATH:
            order.append("close")
        return status

    def spy_issue(*a, **kw):
        seen["key"] = orig_issue(*a, **kw)
        return seen["key"]

    def spy_revoke(key, *a, **kw):
        order.append("revoke")
        return orig_revoke(key, *a, **kw)

    def spy_merge(*a, **kw):
        order.append("merge")
        seen["merged"] = orig_merge(*a, **kw)
        return seen["merged"]

    with contextlib.ExitStack() as stack:
        if real is None:
            fake = stack.enter_context(ScriptedEndpoint(steps))
            stack.enter_context(cc._patched_https_gate())
            sysset, api_key, model, message = cc._system_settings(fake.base_url), cc._EXPECT_KEY, cc._FAKE_MODEL, \
                "mcp-http-live 通しの確かめの質問です。短く答えてください。"
        else:
            fake = None
            sysset = {"openai_endpoint_kind": "custom", "openai_base_url": _REAL_BASE_URL,
                      "openai_auth_header": "bearer", "openai_api_version": ""}
            api_key, model, message = real["api_key"], real["model"], real["message"]
        subprocess.Popen = spy_popen
        mcp_http_turn._request = spy_request
        mcp_keys.issue_key, mcp_keys.revoke_key = spy_issue, spy_revoke
        tool_call_log.merge_call_logs = spy_merge
        try:
            users.create_user(_USER, display_name=_USER)
            conversation = conversations.create_conversation(user_id=_USER, world="v1", title="mcp-http-live")
            prov = A.CodexProvider(reasoning="low", model=model, web_search=False, ollama_base_url=None,
                                   openai_api_key=api_key, system_settings=sysset)
            ctx = A.Ctx(message=message, world="v1",
                        route=lambda msg: {"lens": "qa", "input": msg, "reason": "mcp-http-live",
                                           "confident": True},
                        scope_meta={"world": "v1", "scope_paths": [], "source": "all"},
                        uid=_USER, conversation_id=conversation["id"], personal=personal)
            events = list(prov.run(ctx))
        finally:
            subprocess.Popen = orig_popen
            mcp_http_turn._request = orig_request
            mcp_keys.issue_key, mcp_keys.revoke_key = orig_issue, orig_revoke
            tool_call_log.merge_call_logs = orig_merge
    return TurnRun(events, fake, codex_argvs, order, seen["key"], seen["merged"])


# ---------------------------------------------------------------------------
# 確かめ
# ---------------------------------------------------------------------------

_SKIPPED = "確かめられなかった"


def _skipped(key: str, label: str, why: str) -> cc.CheckResult:
    """`ok` を None にして OK でも NG でもない結果を表す。"""
    return cc.CheckResult(key, label, None, f"{_SKIPPED}: {why}")   # type: ignore[arg-type]


def _tool_result_error(text: str) -> str | None:
    """道具の出力がエラーなら理由を返す。"""
    start = text.find("{")
    try:
        body = json.loads(text[start:]) if start >= 0 else None
    except ValueError:
        return None
    if isinstance(body, dict) and body.get("error"):
        return str(body["error"])
    return None


def _search_output(run: TurnRun) -> str | None:
    return run.fake.model.outputs.get(0)


def _env_sample() -> str:
    return "printenv; echo mcp-http-live-shell-done"


def _steps() -> list[_Step]:
    return [_Step("mcp", arguments={"query": "請求書"}), _Step("shell", command=_env_sample())]


def _call_checks(run: TurnRun, label: str, key: str) -> cc.CheckResult:
    """偽のモデルの function_call で呼んだ Slouch の道具が、tools の一覧に出て、エラーでない結果を返したか。"""
    m = run.fake.model
    if m.failures:
        return cc.CheckResult(key, label, False, " / ".join(m.failures))
    names = {n for ns, n in m.tool_names if ns == _MCP_NAMESPACE}
    if _SEARCH_TOOL not in names:
        return cc.CheckResult(key, label, False, f"tools に Slouch の道具が出ていません（{len(names)} 件）")
    out = _search_output(run)
    if out is None:
        return cc.CheckResult(key, label, False, "道具の出力が偽のモデルに戻ってきませんでした")
    err = _tool_result_error(out)
    if err:
        return cc.CheckResult(key, label, False, f"道具がエラーを返しました: {err}（出力の先頭 200 文字: {out[:200]!r}）")
    rows = getattr(run.merged, "rows", None) or []
    row = next((r for r in rows if r.get("tool") == _SEARCH_TOOL), None)
    if row is None:
        return cc.CheckResult(key, label, False, "呼び出しの記録に ripgrep_search の行がありません")
    if row.get("status") != "ok":
        return cc.CheckResult(key, label, False, f"呼び出しの記録の status={row.get('status')!r}")
    return cc.CheckResult(key, label, True,
                          f"tools に Slouch の道具が {len(names)} 件・ripgrep_search は status=ok・出力 {len(out)} 文字")


def _run_checks(window: Window, port: int, unused: int, add) -> None:
    http_run: TurnRun | None = None
    why = window.start()
    if why:
        for k, lab in (("a", "(a) HTTP のターンで道具を呼べる"), ("b", "(b) 実行の回数のヘッダー"),
                       ("c", "(c) mcp-session-id"), ("d", "(d) モデルのシェルに鍵が渡らない"),
                       ("e", "(e) ターンの終わりの順")):
            add(_skipped(k, lab, f"窓口を起こせませんでした: {why}"))
    else:
        try:
            http_run = _run_turn(_steps())
        except Exception as e:
            add(cc.CheckResult("a", "(a) HTTP のターンの実行", False, f"想定外の例外: {type(e).__name__}: {e}"))
    if http_run is not None:
        add(_call_checks(http_run, "(a) HTTP のターンで Codex が窓口へ Bearer でつながり、Slouch の道具が本物の結果を返す", "a"))
        add(_check_attempt(http_run, window))
        add(_check_session(window))
        add(_check_shell_env(http_run))
        add(_check_close_order(http_run))

    os.environ["SHERPA_MCP_HTTP_PORT"] = str(unused)   # 守ること: 窓口のいない宛先で試す間だけ変える
    try:
        add(_check_unreachable())
    except Exception as e:
        add(cc.CheckResult("f", "(f) 窓口なしのターン", False, f"想定外の例外: {type(e).__name__}: {e}"))
    finally:
        os.environ["SHERPA_MCP_HTTP_PORT"] = str(port)
    _run_personal_checks(window, why, add)


def main(real: dict | None = None) -> int:
    results: list[cc.CheckResult] = []

    def add(r: cc.CheckResult) -> None:
        results.append(r)
        mark = "OK " if r.ok else ("--" if r.ok is None else "NG ")
        print(f"[{mark}] {r.label}")
        print(f"       {r.detail}")

    port = _free_port()
    unused = _free_port()
    with tempfile.TemporaryDirectory(prefix="mcp-http-live-") as tmp:
        workdir = Path(tmp)
        users_dir = workdir / "users"
        users_dir.mkdir()
        try:
            _ensure_live_db()
        except Exception as e:
            add(_skipped("prepare", "準備（専用のデータベース）", f"{type(e).__name__}: {e}"))
            return 1
        os.environ["SHERPA_USERS_DIR"] = str(users_dir)
        os.environ["SHERPA_PG_DSN"] = _live_dsn()
        os.environ["SHERPA_MCP_HTTP_PORT"] = str(port)
        from sherpa.store import db
        db.init_schema()
        add(cc.CheckResult("prepare", f"準備（専用のデータベース {LIVE_DB}・資料フォルダ v1）", True,
                           f"window port={port}"))

        window = Window(port, workdir)
        try:
            _run_checks(window, port, unused, add) if real is None else _run_real_checks(window, real, add)
        finally:
            stopped = window.stop()
        add(cc.CheckResult("stop", "窓口のプロセス（子を含む）を止めた", stopped,
                           "プロセスグループに残りなし" if stopped else "プロセスが残っています"))

    print("\n== まとめ ==")
    for r in results:
        print(f"[{'OK ' if r.ok else ('-- ' if r.ok is None else 'NG ')}] {r.label}")
    ng = [r for r in results if r.ok is False]
    print("\n" + ("NG があります（上記参照）" if ng else "NG なし（確かめられなかった項目があれば上記参照）"))
    return 1 if ng else 0


def _check_attempt(run: TurnRun, window: Window) -> cc.CheckResult:
    label = "(b) 窓口に届く MCP の要求に X-Sherpa-Attempt-No が付き、呼び出しの記録の attempt が空でない"
    posts = [r for r in window.header_rows() if r["method"] == "POST" and r["path"] == "/mcp"]
    if not posts:
        return cc.CheckResult("b", label, False, "窓口に POST /mcp が 1 件も届いていません")
    without = [r for r in posts if not r.get("attempt")]
    rows = getattr(run.merged, "rows", None) or []
    empty = [r for r in rows if r.get("attempt") in (None, "")]
    if without or not rows or empty:
        return cc.CheckResult("b", label, False,
                              f"ヘッダー無しの POST={len(without)}/{len(posts)}・記録の行={len(rows)}・attempt が空の行={len(empty)}")
    return cc.CheckResult("b", label, True,
                          f"POST /mcp {len(posts)} 件すべてにヘッダーあり（値 {sorted({r['attempt'] for r in posts})}）・"
                          f"記録 {len(rows)} 行すべてに attempt あり")


def _check_session(window: Window) -> cc.CheckResult:
    label = "(c) Codex が mcp-session-id を送るか（記録・合否にしない）"
    reqs = [r for r in window.header_rows() if r["path"] == "/mcp"]
    with_session = [r for r in reqs if r["session"]]
    verdict = "送る" if with_session else "送らない"
    return cc.CheckResult("c", label, True,
                          f"{verdict}（/mcp への要求 {len(reqs)} 件中 {len(with_session)} 件に mcp-session-id あり: "
                          f"{[(r['method']) for r in reqs]}）")


def _check_shell_env(run: TurnRun) -> cc.CheckResult:
    label = "(d) モデルのシェルの環境に SHERPA_MCP_HTTP_KEY の値が渡っていない"
    out = run.fake.model.outputs.get(1)
    if out is None:
        return _skipped("d", label, "シェルの道具の出力が偽のモデルに戻ってきませんでした"
                        f"（failures={run.fake.model.failures}）")
    if "mcp-http-live-shell-done" not in out or "PATH=" not in out:
        return _skipped("d", label, f"シェルが環境変数を出しませんでした（出力の先頭 200 文字: {out[:200]!r}）")
    if not run.key:
        return _skipped("d", label, "このターンの鍵を観測できませんでした")
    if run.key in out:
        return cc.CheckResult("d", label, False, "シェルの出力に鍵の値が含まれていました（値は表示しない）")
    named = "SHERPA_MCP_HTTP_KEY" in out
    return cc.CheckResult("d", label, True,
                          f"環境変数の一覧 {out.count(chr(10))} 行に鍵の値なし（変数名の出現: {'あり' if named else 'なし'}）")


def _check_close_order(run: TurnRun) -> cc.CheckResult:
    from sherpa.store import mcp_keys
    label = "(e) ターンの終わりが 閉じる口→鍵の無効化→記録のまとめ の順で、欠け 0・鍵が無効"
    want = ["close", "revoke", "merge"]
    got = [o for o in run.order if o in want]
    missing = getattr(run.merged, "missing", None)
    revoked = bool(run.key) and mcp_keys.lookup_key(run.key) is None
    problems = []
    if got != want:
        problems.append(f"順が {got} です")
    if missing != 0:
        problems.append(f"記録の欠け={missing}")
    if not revoked:
        problems.append("鍵がまだ有効です")
    if problems:
        return cc.CheckResult("e", label, False, " / ".join(problems))
    return cc.CheckResult("e", label, True, f"順={got}・欠け={missing}・鍵は無効")


def _check_unreachable() -> cc.CheckResult:
    label = "(f) 窓口を起こさずにターンを流すと、Codex が道具なしで動き、回答に接続の警告を出さない"
    run = _run_turn([_Step("shell", command="echo mcp-http-live-shell-done")])
    results = [e for e in run.events if isinstance(e, dict) and e.get("type") == "_result"]
    blob = json.dumps(run.events, ensure_ascii=False, default=str)
    if run.fake.model.failures or "mcp-http-live-shell-done" not in (run.fake.model.outputs.get(0) or ""):
        return cc.CheckResult("f", label, False, "シェルの実行結果を確認できません")
    if any("mcp_servers" in a for argv in run.codex_argvs for a in argv) or run.key is not None:
        return cc.CheckResult("f", label, False, "道具のサーバーの設定か鍵が渡されました")
    if any(ns == _MCP_NAMESPACE for ns, _ in run.fake.model.tool_names):
        return cc.CheckResult("f", label, False, "tools に Slouch の道具が出ています")
    if "direct_read_only" in blob or "mcp_http_unreachable" in blob:
        return cc.CheckResult("f", label, False, "回答に不要な接続の警告が出ています")
    if not results or (results[-1].get("env") or {}).get("completion") != "complete":
        return cc.CheckResult("f", label, False, "回答が完了していません")
    return cc.CheckResult("f", label, True, f"codex exec の起動 {len(run.codex_argvs)} 件・道具の設定と鍵なし・接続の警告なし")


def _personal_setup() -> None:
    """確かめ用の利用者と別の利用者の `workspace/files/` に同じ架空の語を持つファイルを置き、個人ファイルの台帳に載せる。"""
    from sherpa import store
    from sherpa.store import users
    users_dir = Path(os.environ["SHERPA_USERS_DIR"])
    for uid, name, text in ((_USER, _PERSONAL_FILE, f"一行目\n合言葉は {_PERSONAL_WORD} です\n三行目\n"),
                            (_OTHER_USER, _OTHER_FILE, f"合言葉は {_PERSONAL_WORD}（{_OTHER_MARK}）\n")):
        users.create_user(uid, display_name=uid)
        files = users_dir / uid / "workspace" / "files"
        files.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        (files / name).write_bytes(data)
        store.record_workspace_file(uid, name, name, len(data), hashlib.sha256(data).hexdigest())


def _personal_cleanup() -> None:
    """`_personal_setup` が置いたファイルと台帳の行を消す（専用のデータベースの中だけ）。"""
    from sherpa.store.db import _connect
    users_dir = Path(os.environ["SHERPA_USERS_DIR"])
    for uid, name in ((_USER, _PERSONAL_FILE), (_OTHER_USER, _OTHER_FILE)):
        (users_dir / uid / "workspace" / "files" / name).unlink(missing_ok=True)
    with _connect() as c:
        c.execute("DELETE FROM personal_workspace_files WHERE user_id = ANY(%s)", ([_USER, _OTHER_USER],))


def _personal_steps() -> list[_Step]:
    from sherpa.parts.read import personal
    return [_Step("mcp", name="personal_search", arguments={"terms": [_PERSONAL_WORD]}),
            _Step("mcp", name="personal_read", arguments={"id": personal.ID_PREFIX + _PERSONAL_FILE})]


def _readable(text: str | None) -> str:
    """道具の出力の本文に、JSON の \\u エスケープを戻した写しを足す（日本語の語をそのまま探せるようにする）。"""
    if not text:
        return ""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    try:
        body = json.loads(text[min(starts):]) if starts else None
    except ValueError:
        return text
    return text + "\n" + json.dumps(body, ensure_ascii=False)


def _personal_check(run: TurnRun, key: str, label: str) -> tuple[cc.CheckResult, dict]:
    """個人ファイルの道具が tools に出て、本人のファイルに当たり、別の利用者のファイルに当たらないか。"""
    m = run.fake.model
    names = {n for ns, n in m.tool_names if ns == _MCP_NAMESPACE}
    search, read = _readable(m.outputs.get(0)), _readable(m.outputs.get(1))
    problems = list(m.failures)
    problems += [f"tools に {n} がありません" for n in ("personal_search", "personal_read") if n not in names]
    for out, tool in ((search, "personal_search"), (read, "personal_read")):
        err = _tool_result_error(out) if out else "出力が偽のモデルに戻ってきませんでした"
        if err:
            problems.append(f"{tool}: {err}")
    own = _PERSONAL_FILE in search and _PERSONAL_WORD in search
    other = _OTHER_FILE in search or _OTHER_MARK in search or _OTHER_MARK in read
    if not own:
        problems.append(f"personal_search の結果に本人のファイルが出ません（先頭 200 文字: {search[:200]!r}）")
    if other:
        problems.append("別の利用者のファイルが結果に出ました")
    if _PERSONAL_WORD not in read:
        problems.append(f"personal_read の結果に本人のファイルの中身がありません（先頭 200 文字: {read[:200]!r}）")
    rows = getattr(run.merged, "rows", None) or []
    status = {r.get("tool"): r.get("status") for r in rows if r.get("tool") in ("personal_search", "personal_read")}
    if status != {"personal_search": "ok", "personal_read": "ok"}:
        problems.append(f"呼び出しの記録の status={status}")
    summary = {"own": own, "other": other, "status": status, "tools": sorted(n for n in names if n.startswith("personal"))}
    if problems:
        return cc.CheckResult(key, label, False, " / ".join(problems)), summary
    return cc.CheckResult(key, label, True,
                          f"tools に {summary['tools']}・本人のファイルに当たる・別の利用者のファイルに当たらない・"
                          f"記録の status={status}"), summary


def _run_personal_checks(window: Window, why: str | None, add) -> None:
    """(i) 個人ファイルの道具を呼び、(k) 並べた呼び出しの届き方を記録する。"""
    label_i = "(i) HTTP のターンで個人ファイルの道具が出て、本人のファイルだけに当たる"
    try:
        _personal_setup()
    except Exception as e:
        add(cc.CheckResult("i", "(i) 個人ファイルの準備", False, f"想定外の例外: {type(e).__name__}: {e}"))
        return
    try:
        if why:
            add(_skipped("i", label_i, f"窓口を起こせませんでした: {why}"))
        else:
            try:
                result, _summary = _personal_check(_run_turn(_personal_steps(), personal=True), "i", label_i)
                add(result)
            except Exception as e:
                add(cc.CheckResult("i", label_i, False, f"想定外の例外: {type(e).__name__}: {e}"))
        if not why:
            add(_check_parallel(window))
    finally:
        _personal_cleanup()


def _check_parallel(window: Window) -> cc.CheckResult:
    """偽のモデルが 1 回の応答で Slouch の道具を 3 つ返したとき、窓口に届いた tools/call の時間が重なるか（記録・合否にしない）。"""
    label = "(k) 1 回の応答の 3 つの道具の呼び出しを Codex が窓口へ同時に送るか（記録・合否にしない）"
    before = time.time()
    try:
        run = _run_turn([_Step("mcp", parallel=[{"query": q} for q in _PARALLEL_QUERIES])])
    except Exception as e:
        return _skipped("k", label, f"想定外の例外: {type(e).__name__}: {e}")
    calls = sorted((r for r in window.call_rows() if r["t0"] >= before), key=lambda r: r["t0"])
    if len(calls) < 2:
        return _skipped("k", label, f"窓口に届いた tools/call が {len(calls)} 件（failures={run.fake.model.failures}）")
    overlap = any(b["t0"] < max(a["t1"] for a in calls[:i + 1]) for i, b in enumerate(calls[1:]))
    spans = [f"+{(r['t0'] - calls[0]['t0']) * 1000:.0f}〜+{(r['t1'] - calls[0]['t0']) * 1000:.0f}ms" for r in calls]
    errors = sum(1 for n in range(len(_PARALLEL_QUERIES)) if _tool_result_error(run.fake.model.outputs.get(n) or ""))
    return cc.CheckResult("k", label, True,
                          f"{'同時（時間が重なる）' if overlap else '順（時間が重ならない）'}・届いた {len(calls)} 件 {spans}・"
                          f"偽のモデルに戻った出力 {len(run.fake.model.outputs)} 件（エラー {errors}）")


def _real_message() -> str:
    return f"「{_REAL_WORD}」という語を Slouch の道具で検索して、どのファイルにあるか答えてください。"


def _answer_and_usage(run: TurnRun) -> tuple[str, dict]:
    results = [e for e in run.events if isinstance(e, dict) and e.get("type") == "_result"]
    env = (results[0].get("env") or {}) if results else {}
    headline = str(results[0].get("headline") or env.get("headline") or "") if results else ""
    tokens = {}
    for src in (env.get("usage"), env.get("codex_usage_total")):
        for k, v in (src or {}).items():
            if isinstance(v, int) and not isinstance(v, bool) and k.endswith("tokens"):
                tokens.setdefault(k, v)
    return headline, tokens


def _run_real_checks(window: Window, real: dict, add) -> None:
    """本物の OpenAI につなぐ 1 ターン（HTTP のみ）。合否にする項目は (a)(b)(e)、(c)(h) は記録だけ、(d) は確かめない。"""
    why = window.start()
    if why:
        add(_skipped("a", "(a) HTTP のターンで道具を呼べる", f"窓口を起こせませんでした: {why}"))
        return
    try:
        run = _run_turn([], real=real)
    except Exception as e:
        add(cc.CheckResult("a", "(a) HTTP のターンの実行", False, f"想定外の例外: {type(e).__name__}"))
        return
    rows = getattr(run.merged, "rows", None) or []
    ok_rows = [r for r in rows if r.get("status") == "ok"]
    bad_rows = [r for r in rows if r.get("status") != "ok"]
    posts = [r for r in window.header_rows() if r["method"] == "POST" and r["path"] == "/mcp"]
    problems = []
    if not posts or not all(r["bearer"] for r in posts):
        problems.append(f"Bearer 付きの POST /mcp={sum(1 for r in posts if r['bearer'])}/{len(posts)}")
    if not ok_rows:
        problems.append("エラーでない道具の呼び出しの行がありません")
    label = "(a) 窓口へ Bearer でつながり、モデルが Slouch の道具を 1 回以上呼んでエラーでない結果を受けた"
    add(cc.CheckResult("a", label, not problems,
                       " / ".join(problems) if problems else
                       f"POST /mcp {len(posts)} 件すべて Bearer 付き・記録 {len(rows)} 行（ok={len(ok_rows)}・"
                       f"ok 以外={len(bad_rows)}: {sorted({str(r.get('tool')) + ':' + str(r.get('status')) for r in bad_rows})}）・"
                       f"道具={sorted({r.get('tool') for r in rows})}"))
    add(_check_attempt(run, window))
    add(_check_session(window))
    add(_skipped("d", "(d) モデルのシェルに鍵が渡らない", "本物のモデルでは指示しない"))
    add(_check_close_order(run))
    headline, tokens = _answer_and_usage(run)
    named = [f for f in _REAL_FILES if f in headline]
    add(cc.CheckResult("h", f"(h) 回答の文に「{_REAL_WORD}」のあるファイルの名前が入っている（記録・合否にしない）", True,
                       f"入っていた名前={named}（期待 {list(_REAL_FILES)}）・回答 {len(headline)} 文字"))
    add(cc.CheckResult("tokens", "使ったトークン数（Codex の利用の記録・費用の目安）", True,
                       json.dumps(tokens, ensure_ascii=False) if tokens else "取れませんでした"))


def _real_args() -> dict | None:
    """`--real-openai` の入力を整える。鍵が無ければ None を返し、確かめられなかったことを出す。"""
    from sherpa import agents as A
    ap = argparse.ArgumentParser(description="本物の OpenAI につなぐ 1 ターン（HTTP のみ）")
    ap.add_argument("--real-openai", action="store_true", required=True)
    ap.add_argument("--model", default=None, help="既定は CodexProvider の既定のモデル")
    args = ap.parse_args()
    key = os.environ.get("OPENAI_API_KEY", "")
    if not key:
        print("[-- ] 本物の OpenAI の 1 ターン\n       確かめられなかった: 環境変数 OPENAI_API_KEY がありません")
        return None
    return {"api_key": key, "model": args.model or A.CodexProvider.model, "message": _real_message()}


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--serve":
        _serve(int(sys.argv[2]), sys.argv[3])
    elif "--real-openai" in sys.argv[1:]:
        real_args = _real_args()
        sys.exit(0 if real_args is None else main(real_args))
    else:
        sys.exit(main())
