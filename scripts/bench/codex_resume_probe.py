"""固定版の Codex CLI が、道具の結果と止めた後の resume をモデルへどう渡すかを、偽のモデルで確かめる（有料の API は呼ばない）。

確かめること:
  ① 道具の呼び出しの途中でプロセスグループごと SIGKILL した後、`codex exec resume` が通り、次の要求に何が載るか
  ② 道具の結果の `content` が 2 件のとき、2 件ともモデルへ届くか
  ③ 道具の結果が誤り（`isError: true`）のとき、その文がモデルへ届くか

使い方:
  python3 scripts/bench/codex_resume_probe.py --codex <codex の実行ファイル> [--out <記録の置き場>]
終了コードは 3 つとも期待どおりなら 0、どれかが外れたら 1。偽のモデルが受けた要求は `--out` に残る。
偽の道具のサーバーはこのファイル自身（`mcp <mode>` で起動）。
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

MODEL = "probe-model"
SERVER = "probe"
TOOL = "read_doc"
SECOND_TEXT = "PROGRESS_NOTE: second content item"
FIRST_TEXT = "RESULT_JSON: first content item"
ERROR_TEXT = "WRITE_STAGE: tool refused"
RESUME_PROMPT = "WRITE_NOW: 道具を使わずに回答を書いてください"
FINAL_TEXT = "FINAL_ANSWER"
USAGE = {"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 2}


# ---- 偽の道具のサーバー（stdio の MCP） ----

def run_mcp(mode: str, marker: str) -> None:
    """`mode`: content2＝text を 2 件返す／error＝isError で返す／hang＝呼ばれた印を書いて返さない。"""
    tools = [{"name": TOOL, "description": "read a doc",
              "inputSchema": {"type": "object", "properties": {"doc_id": {"type": "string"}},
                              "required": ["doc_id"]}}]

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        mid, meth = m.get("id"), m.get("method")
        if mid is None:
            continue
        if meth == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": m["params"].get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "0"}}})
        elif meth == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})
        elif meth == "tools/call":
            if mode == "hang":
                Path(marker).write_text("called")
                time.sleep(600)
                continue
            if mode == "error":
                result = {"content": [{"type": "text", "text": ERROR_TEXT}], "isError": True}
            else:
                result = {"content": [{"type": "text", "text": FIRST_TEXT},
                                      {"type": "text", "text": SECOND_TEXT}]}
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "not found"}})


# ---- 偽のモデル（Responses の SSE） ----

class FakeModel:
    """最初の要求には道具の呼び出しを返し、道具の呼び出しが履歴にある要求と resume の指示を含む要求には本文を返す。受けた要求の本体はすべて控える。"""

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.requests: list[dict] = []
        self.issued: list[str] = []  # この偽のモデルが返した道具の呼び出しの call_id
        self.lock = threading.Lock()
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
                with fake.lock:
                    fake.requests.append(body)
                    n = len(fake.requests)
                (fake.out_dir / f"req-{n:02d}.json").write_text(json.dumps(body, ensure_ascii=False, indent=1))
                item = fake._reply(body, n)
                if item["type"] == "function_call":
                    fake.issued.append(item["call_id"])
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for ev in ({"type": "response.created", "response": {"id": f"r{n}"}},
                           {"type": "response.output_item.done", "output_index": 0, "item": item},
                           {"type": "response.completed", "response": {"id": f"r{n}", "usage": USAGE}}):
                    self.wfile.write(f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode())

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @staticmethod
    def _reply(body: dict, n: int) -> dict:
        items = body.get("input", [])
        has_call = any(i.get("type") == "function_call" for i in items)
        wants_write = any(RESUME_PROMPT in json.dumps(i, ensure_ascii=False) for i in items
                          if i.get("type") == "message")
        if has_call or wants_write:
            return {"type": "message", "id": f"m{n}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": FINAL_TEXT, "annotations": []}]}
        return {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": TOOL,
                "namespace": f"mcp__{SERVER}", "arguments": json.dumps({"doc_id": "a.txt"}),
                "status": "completed"}

    def close(self):
        self.httpd.shutdown()


# ---- Codex の起動 ----

def write_home(home: Path, port: int, mode: str, marker: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    args = json.dumps(["-I", str(Path(__file__).resolve()), "mcp", mode, str(marker)])
    (home / "config.toml").write_text("\n".join([
        f'model = "{MODEL}"',
        'model_provider = "probe"',
        'approval_policy = "never"',
        '[model_providers.probe]',
        'name = "probe"',
        f'base_url = "http://127.0.0.1:{port}/v1"',
        'wire_api = "responses"',
        'request_max_retries = 0',
        'stream_max_retries = 0',
        f'[mcp_servers.{SERVER}]',
        f'command = {json.dumps(sys.executable)}',
        f'args = {args}',
        'default_tools_approval_mode = "approve"',
        '',
    ]))


def codex_argv(codex: str, cwd: Path, resume_sid: str | None, prompt: str) -> list[str]:
    av = [codex, "exec", "--json", "--skip-git-repo-check", "-C", str(cwd), "-m", MODEL,
          "--sandbox", "read-only"]
    if resume_sid:
        av += ["resume", resume_sid]
    return av + [prompt]


def run_codex(argv, home: Path, timeout: float, kill_when: Path | None = None) -> tuple[int | None, list[dict], bool]:
    """codex を独立のセッションで起動し、JSON の行を集める。`kill_when` のファイルが現れたらプロセスグループごと SIGKILL する（製品の打ち切りと同じ手順）。"""
    env = {**os.environ, "CODEX_HOME": str(home)}
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=env, start_new_session=True)
    events: list[dict] = []
    killed = False

    def reader():
        for raw in proc.stdout:
            try:
                events.append(json.loads(raw))
            except ValueError:
                pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        if kill_when is not None and kill_when.exists():
            time.sleep(0.3)
            os.killpg(proc.pid, signal.SIGKILL)
            killed = True
            break
        time.sleep(0.1)
    if proc.poll() is None and not killed:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    t.join(timeout=5)
    return proc.returncode, events, killed


def _thread_id(events):
    for e in events:
        if e.get("type") == "thread.started":
            return e.get("thread_id")
    return None


def _agent_text(events):
    return [e["item"].get("text") for e in events
            if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message"]


def _outputs(req: dict) -> list:
    return [i for i in req.get("input", []) if i.get("type") in ("function_call", "function_call_output")]


# ---- 3 つの確かめ ----

def probe_content(codex, base: Path, mode: str) -> dict:
    out = base / mode
    out.mkdir(parents=True, exist_ok=True)
    fake = FakeModel(out)
    try:
        write_home(out / "home", fake.port, mode, out / "called")
        (out / "cwd").mkdir(exist_ok=True)
        rc, events, _ = run_codex(codex_argv(codex, out / "cwd", None, "hello"), out / "home", 120)
    finally:
        fake.close()
    second = fake.requests[1] if len(fake.requests) > 1 else {}
    tail = _outputs(second)
    out_items = [i.get("output") for i in tail if i.get("type") == "function_call_output"]
    dumped = json.dumps(out_items, ensure_ascii=False)
    if mode == "content2":
        ok = FIRST_TEXT in dumped and SECOND_TEXT in dumped
    else:
        ok = ERROR_TEXT in dumped
    return {"mode": mode, "returncode": rc, "requests": len(fake.requests), "ok": ok,
            "function_call_output": out_items, "agent_messages": _agent_text(events)}


def probe_resume(codex, base: Path) -> dict:
    out = base / "resume"
    out.mkdir(parents=True, exist_ok=True)
    fake = FakeModel(out)
    try:
        marker = out / f"called-{uuid.uuid4().hex}"  # 実行ごとに新しい印（前回の印で止めない）
        write_home(out / "home", fake.port, "hang", marker)
        (out / "cwd").mkdir(exist_ok=True)
        rc1, ev1, killed = run_codex(codex_argv(codex, out / "cwd", None, "hello"), out / "home", 120,
                                     kill_when=marker)
        sid = _thread_id(ev1)
        n_before = len(fake.requests)
        rc2, ev2, _ = (None, [], False)
        if sid:
            rc2, ev2, _ = run_codex(codex_argv(codex, out / "cwd", sid, RESUME_PROMPT), out / "home", 120)
    finally:
        fake.close()
    after = fake.requests[n_before:]
    first_after = after[0] if after else {}
    tail = _outputs(first_after)
    has_user = any(RESUME_PROMPT in json.dumps(i, ensure_ascii=False) for i in first_after.get("input", [])
                   if i.get("type") == "message")
    texts = _agent_text(ev2)
    # 今回の実行で出した道具の呼び出しが、resume の要求に載っていること
    this_call = any(i.get("type") == "function_call" and i.get("call_id") in fake.issued for i in tail)
    ok = bool(killed and sid and rc2 == 0 and has_user and this_call and FINAL_TEXT in texts)
    return {"mode": "resume", "killed_mid_call": killed, "first_returncode": rc1, "thread_id": sid,
            "resume_returncode": rc2, "requests_after_resume": len(after),
            "resume_request_has_prompt": has_user, "resume_request_tool_items": tail,
            "agent_messages_after_resume": texts,
            "resume_events": sorted({e.get("type") for e in ev2}), "ok": ok}


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "mcp":
        run_mcp(sys.argv[2], sys.argv[3])
        return 0
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--codex", required=True)
    ap.add_argument("--out")
    a = ap.parse_args()
    base = Path(a.out) if a.out else Path(tempfile.mkdtemp(prefix="codex-resume-probe-"))
    base.mkdir(parents=True, exist_ok=True)
    version = subprocess.run([a.codex, "--version"], capture_output=True, text=True).stdout.strip()
    results = [probe_resume(a.codex, base), probe_content(a.codex, base, "content2"),
               probe_content(a.codex, base, "error")]
    print(json.dumps({"codex": version, "out": str(base), "results": results}, ensure_ascii=False, indent=1))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
