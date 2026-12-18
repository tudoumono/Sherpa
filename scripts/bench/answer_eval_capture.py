"""質問から回答までの測定（`answer_eval.py --capture-input`）の、モデルへ渡す入力の内訳。
Codex と Ollama の間に 127.0.0.1 の中継を置いて要求をそのまま転送し、要求ごとに部品（基本の指示・AGENTS.md の節・依頼文・
会話の履歴・道具の説明）の文字数だけを記録する。
守ること: 本文・資料名は記録しない（部品名と文字数だけ。AGENTS.md の節は見出しの文字列で呼ぶ）。
"""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
from urllib.parse import urlsplit

_HOP = {"expect", "connection", "keep-alive", "transfer-encoding", "content-length", "host", "proxy-connection", "upgrade"}
_TAG = re.compile(r"^\s*<([A-Za-z_][A-Za-z0-9_ -]*)>")
_AGENTS_END = re.compile(r"</INSTRUCTIONS>", re.I)
_AGENTS = "AGENTS.md instructions"


def _texts(content) -> list[str]:
    """メッセージの content を要素ごとの文にする（1 メッセージに複数の要素があっても混ぜない）。"""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [c.get("text") or "" for c in content if isinstance(c, dict)]
    return []


def _text(content) -> str:
    return "".join(_texts(content))


def _agents_parts(text: str) -> list[tuple[str, int]]:
    """AGENTS.md の本文を `#`・`##` の見出しで節に分け、(節の名前, 文字数) にする。見出しより前は「前書き」。"""
    parts: list[tuple[str, int]] = []
    name, size = "前書き", 0
    for line in text.splitlines(keepends=True):
        m = re.match(r"^#{1,2} (.+)", line)
        if m:
            if size:
                parts.append((name, size))
            name, size = m.group(1).strip()[:40], 0
        size += len(line)
    if size:
        parts.append((name, size))
    return [("AGENTS.md: 見出し" if n.startswith(_AGENTS) else f"AGENTS.md: {n}", s) for n, s in parts]


def _tool_parts(tools, prefix: str = "") -> list[tuple[str, int]]:
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if isinstance(t.get("tools"), list):
            out += _tool_parts(t["tools"], f"{prefix}{t.get('name') or t.get('namespace') or ''}.")
            continue
        name = t.get("name") or (t.get("function") or {}).get("name") or t.get("type") or "?"
        out.append((f"道具: {prefix}{name}", len(json.dumps(t, ensure_ascii=False))))
    return out


def _message_parts(role, text: str, is_last_user: bool) -> list[tuple[str, int]]:
    """メッセージの 1 つの文を部品に分ける。AGENTS.md は `</INSTRUCTIONS>` までを節に分け、以降は通常の分類へ戻す。"""
    if _AGENTS in text[:300]:
        m = _AGENTS_END.search(text)
        head, tail = (text[:m.end()], text[m.end():]) if m else (text, "")
        return _agents_parts(head) + (_message_parts(role, tail.lstrip(), is_last_user) if tail.strip() else [])
    if role == "system":
        return [("基本の指示", len(text))]
    if is_last_user and not text.lstrip().startswith("<"):
        return [("依頼文", len(text))]
    tag = _TAG.match(text)
    if tag:
        return [(f"{'開発者の指示' if role == 'developer' else '文脈'}: <{tag.group(1)}>", len(text))]
    if role == "developer":
        return [("開発者の指示", len(text))]
    return [("会話の履歴", len(text))]


def input_parts(body: dict) -> list[dict]:
    """Responses API（`instructions`・`input`・`tools`）か Chat Completions（`messages`・`tools`）の要求を、部品ごとの文字数にする。"""
    parts: list[tuple[str, int]] = []
    if isinstance(body.get("instructions"), str):
        parts.append(("基本の指示", len(body["instructions"])))
    items = body.get("input") if isinstance(body.get("input"), list) else body.get("messages") or []
    msgs = [i for i in items if isinstance(i, dict)]
    def plain_user(i: dict) -> bool:
        return i.get("role") == "user" and any(t and _AGENTS not in t[:300] and not t.lstrip().startswith("<")
                                               for t in _texts(i.get("content")))

    last_user = max((n for n, i in enumerate(msgs) if plain_user(i)), default=None)
    for n, item in enumerate(msgs):
        role, kind = item.get("role"), item.get("type") or "message"
        if kind != "message" and role is None:
            parts.append(("会話の履歴（道具・推論）", len(json.dumps(item, ensure_ascii=False))))
            continue
        for text in _texts(item.get("content")):
            parts += _message_parts(role, text, n == last_user)
    parts += _tool_parts(body.get("tools"))
    merged: dict = {}
    for name, size in parts:
        merged[name] = merged.get(name, 0) + size
    return [{"part": k, "chars": v} for k, v in merged.items()]


def with_tokens(parts: list[dict], input_tokens: int | None) -> dict:
    """部品の文字数の合計と、最初の往復の入力トークンを文字数の割合で配った目安。"""
    total = sum(p["chars"] for p in parts)
    rows = [{**p, "tokens_est": round(p["chars"] / total * input_tokens) if total and input_tokens else None} for p in parts]
    return {"total_chars": total, "input_tokens": input_tokens,
            "parts": sorted(rows, key=lambda r: -r["chars"])}


class InputProxy:
    """127.0.0.1 の中継。Ollama（`upstream`）へそのまま転送し、モデルへの要求の部品ごとの文字数を `records` に積む。"""

    def __init__(self, upstream: str):
        from http.server import ThreadingHTTPServer
        u = urlsplit(upstream)
        if u.scheme != "http" or not u.hostname:
            raise ValueError("中継できるのは http の接続先だけです")
        self.host, self.port = u.hostname, u.port or 80
        self.lock = threading.Lock()
        self.records: list[dict] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def record(self, path: str, raw: bytes) -> None:
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            return
        if isinstance(body, dict) and ("input" in body or "messages" in body):
            with self.lock:
                self.records.append({"t": time.time(), "path": path, "parts": input_parts(body)})

    def first_after(self, t0: float) -> dict | None:
        with self.lock:
            return next((r for r in self.records if r["t"] >= t0), None)


def _handler(proxy: InputProxy):
    from http.server import BaseHTTPRequestHandler

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            pass

        def _forward(self):
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                self.send_error(411, "Length Required")
                return
            if self.headers.get("Expect", "").lower() == "100-continue":
                self.send_response_only(100)
                self.end_headers()
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
            if self.command == "POST":
                proxy.record(self.path, raw)
            conn = http.client.HTTPConnection(proxy.host, proxy.port, timeout=3600)
            try:
                headers = {k: v for k, v in self.headers.items() if k.lower() not in _HOP}
                conn.request(self.command, self.path, body=raw or None, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in _HOP:
                        self.send_header(k, v)
                self.end_headers()
                while chunk := resp.read1(65536):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            finally:
                conn.close()

        do_GET = do_POST = do_HEAD = _forward

    return Handler


def render(first: dict | None) -> list[str]:
    """最初の入力の内訳の表（Markdown の行）。"""
    if not first:
        return []
    out = ["", f"### 最初の往復の入力の内訳（{first['qid']}・文字数の合計 {first['total_chars']:,}・"
               f"入力トークン {first['input_tokens'] or '-'}・トークンは文字数の割合で配った目安）", "",
           "| 部品 | 文字数 | トークンの目安 |", "|---|---:|---:|"]
    out += [f"| {p['part']} | {p['chars']:,} | {p['tokens_est'] if p['tokens_est'] is not None else '-'} |" for p in first["parts"]]
    return out
