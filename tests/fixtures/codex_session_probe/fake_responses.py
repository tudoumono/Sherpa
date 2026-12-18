"""手順の表どおりに応答を返す偽の OpenAI 互換 API（Responses の SSE）。有料の API を呼ばずに固定版 Codex の記録の形を確かめる。

使い方: python3 fake_responses.py <port> <plan.json> <要求の控えの置き場>
手順の表は {"parent": [item, ...], "child": [item, ...]}。入力の文（message）に "CHILD_TASK" を含めば子・それ以外は親。
何手目かは入力の中の道具の出力の数で決める（状態を持たない）。表が尽きたら "done" の文を返す。
"""
import http.server
import json
import os
import sys

PORT = int(sys.argv[1])
with open(sys.argv[2], encoding="utf-8") as _f:
    PLAN = json.load(_f)
OUT = sys.argv[3]
USAGE = {"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 1,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 2}
_OUTPUT_TYPES = ("function_call_output", "custom_tool_call_output")
_seq = [0]


def _sse(ev):
    return f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode()


def _role(body):
    msgs = [i for i in body.get("input", []) if i.get("type") == "message"]
    return "child" if "CHILD_TASK" in json.dumps(msgs, ensure_ascii=False) else "parent"


def _tool_names(body):
    names = []
    for t in body.get("tools", []) or []:
        names.append(t.get("name") or t.get("type"))
        names += [f"{t.get('name')}.{x.get('name')}" for x in t.get("tools", []) or []]
    for i in body.get("input", []):
        if i.get("type") == "additional_tools":
            for t in i.get("tools", []):
                names += [f"{t.get('name')}.{x.get('name')}" for x in t.get("tools", []) or []]
    return names


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        role = _role(body)
        step = sum(1 for i in body.get("input", []) if i.get("type") in _OUTPUT_TYPES)
        _seq[0] += 1
        outs = [i for i in body.get("input", []) if i.get("type") in _OUTPUT_TYPES]
        with open(os.path.join(OUT, "seen.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"n": _seq[0], "role": role, "step": step, "model": body.get("model"),
                                "tools": _tool_names(body) if step == 0 else None, "outputs": outs}, ensure_ascii=False) + "\n")
        steps = PLAN.get(role, [])
        if step < len(steps):
            item = dict(steps[step])
            item.setdefault("id", f"fc_{role}_{step}")
            item.setdefault("call_id", f"call_{role}_{step}")
            item.setdefault("status", "completed")
        else:
            item = {"type": "message", "id": f"m_{role}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": f"done {role}", "annotations": []}]}
        rid = f"r{_seq[0]}"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        self.wfile.write(_sse({"type": "response.created", "response": {"id": rid}}))
        self.wfile.write(_sse({"type": "response.output_item.done", "output_index": 0, "item": item}))
        self.wfile.write(_sse({"type": "response.completed", "response": {"id": rid, "usage": USAGE}}))


http.server.HTTPServer(("127.0.0.1", PORT), H).serve_forever()
