"""OpenAI の有料の測定の中継: Codex・Sherpa から OpenAI への要求を 127.0.0.1 の TLS で受け、通す前に費用の線を確かめてから上流へ送る。

要求ごとに 最悪額（入力の上限＝送る本文の UTF-8 のバイト数・出力の上限 × 最も高い単価）を押さえ、確定した費用 ＋ 通している最中の
最悪額 ＋ この要求の最悪額 が線（run）と 1 問の上限の両方以下のときだけ送る。応答の usage で確定し、読めない・切れた応答は最悪額で確定する。
守ること: 上流は https の OpenAI の決まった宛先だけ。本物の鍵はこのプロセスの中だけに持ち、受けた合言葉（この回だけの値）と差し替えて送る。
鍵・本文・ヘッダは記録しない（記録は要求の番号・モデル・usage の数・見積もりだけ）。
"""
from __future__ import annotations

import datetime
import hmac
import http.client
import http.server
import json
import math
import re
import secrets
import ssl
import sys
import threading
from pathlib import Path

UPSTREAM = ("api.openai.com", 443)
ROUTES = {("POST", "/v1/responses"), ("GET", "/v1/models")}   # 転送してよいメソッドとパスの組（ほかは転送の前に断る）
FREE_REJECTS = (400, 401, 403, 404, 429)   # 推論の前に断られる＝課金されない応答
INPUT_MARGIN, INPUT_FIXED = 1.05, 2000   # 入力の見積もり＝本文（送る JSON）の o200k のトークン数 × 1.05 ＋ 2,000
ENC_RATIO, ENC_MARGIN = 2.16, 2   # 暗号化された推論を含む要求の入力の上限＝バイト数 ÷ 2.16（実測の最小の比） × 2。比は保証ではない
LONG_GATE = 240_000   # 入力の見積もりがこれを超える要求は送らない（長い入力の割り増しの境 272K に 12% の余裕）
_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "proxy-connection", "upgrade"}
_DROP = _HOP | {"host", "authorization", "api-key", "accept-encoding", "content-encoding"}
RESP_HEADERS = {"content-type", "cache-control", "x-request-id", "openai-processing-ms"}   # 子へ返す応答ヘッダ（200 のとき）


def o200k_counter():
    """本文のトークン数を数える関数（tiktoken の o200k_base）。使えなければ理由付きで止める。"""
    try:
        import tiktoken
        enc = tiktoken.get_encoding("o200k_base")
    except Exception as e:
        raise SystemExit(f"[NG ] 中継には tiktoken の o200k_base が要ります（{type(e).__name__}）。"
                         "uv run --with tiktoken==0.14.0 で起動してください") from None
    return lambda text: len(enc.encode(text, disallowed_special=()))


def input_bound(tokens: int) -> int:
    """入力のトークン数の見積もり（本文のトークン数に決まった余裕を足す）。長い入力の割り増しの判定にだけ使う。"""
    return math.ceil(tokens * INPUT_MARGIN) + INPUT_FIXED


def has_encrypted(body: dict) -> bool:
    """入力に暗号化された推論（encrypted_content つきの reasoning）を含むか。"""
    return any(isinstance(it, dict) and it.get("type") == "reasoning" and it.get("encrypted_content") for it in body.get("input", []))


def input_tokens_bound(body: dict, raw_bytes: int) -> int:
    """課金の入力トークンの最悪値。通常は本文のバイト数。暗号化された推論を含むときは 実測の最小の比（2.16 バイト／トークン）で割って
    2 倍した値（保証ではない・usage で上回れば中継が止まる）。"""
    return math.ceil(raw_bytes / ENC_RATIO * ENC_MARGIN) if has_encrypted(body) else raw_bytes


def make_tls(dir_: Path, extra_ca: str) -> tuple[Path, Path]:
    """この回だけの CA と 127.0.0.1 の証明書を作り、(サーバーの証明書と鍵, 子に渡す CA の束＝extra_ca ＋ この CA) を返す。"""
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    now = datetime.datetime.now(datetime.UTC)
    ca_key, leaf_key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "answer-eval relay CA")])
    usage = dict.fromkeys(("digital_signature", "content_commitment", "key_encipherment", "data_encipherment", "key_agreement",
                           "key_cert_sign", "crl_sign", "encipher_only", "decipher_only"), False)

    def build(name, key, ca: bool):
        b = (x509.CertificateBuilder().subject_name(name).issuer_name(ca_name).public_key(key.public_key())
             .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
             .not_valid_after(now + datetime.timedelta(days=2))
             .add_extension(x509.BasicConstraints(ca=ca, path_length=0 if ca else None), True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
             .add_extension(x509.KeyUsage(**{**usage, **({"key_cert_sign": True, "crl_sign": True} if ca
                                                         else {"digital_signature": True})}), True))
        if not ca:
            b = (b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
                 .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False))
        return b.sign(ca_key, hashes.SHA256())

    ca = build(ca_name, ca_key, True)
    leaf = build(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]), leaf_key, False)
    pem = serialization.Encoding.PEM
    server = dir_ / "relay-server.pem"
    server.write_bytes(leaf.public_bytes(pem) + leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                                                       serialization.NoEncryption()))
    server.chmod(0o600)
    bundle = dir_ / "relay-ca-bundle.pem"
    bundle.write_bytes(Path(extra_ca).read_bytes() + b"\n" + ca.public_bytes(pem))
    return server, bundle


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def usage_of(obj, max_output: int | None = None) -> tuple[int, int, int] | None:
    """Responses API の usage（または usage を持つ response）から (入力, うちキャッシュ, 出力)。
    守ること: 整数で、内訳と合計が整合する（合計＝入力＋出力・キャッシュ ≤ 入力・出力 ≤ 送った max_output_tokens）ときだけ値を返す。ほかはすべて None（呼び出し側が最悪額で確定して止める）。"""
    u = obj.get("usage") if isinstance(obj, dict) else None
    if not isinstance(u, dict):
        return None
    i, o, t = u.get("input_tokens"), u.get("output_tokens"), u.get("total_tokens")
    details = u.get("input_tokens_details")
    if details is not None and not isinstance(details, dict):
        return None
    c = (details or {}).get("cached_tokens", 0)
    if not all(_int(v) for v in (i, c, o, t)) or c > i or t != i + o or (max_output is not None and o > max_output):
        return None
    return i, c, o


# 送ってよい要求の形（固定版の Codex 0.162.1 が Sherpa の測定で送る形だけ・tests/fixtures/answer_eval/codex_0.162.1_requests.json）。
# 守ること: ここに無い欄・型・値が 1 つでもあれば送らない（断る種類を足していく形にしない）。
TOP_KEYS = {"model", "stream", "input", "tools", "tool_choice", "parallel_tool_calls", "reasoning", "store", "include",
            "prompt_cache_key", "text", "client_metadata", "max_output_tokens", "service_tier"}
FIXED = {"stream": (True,), "store": (False,), "tool_choice": ("auto",), "service_tier": (None, "default"),
         "include": ([], ["reasoning.encrypted_content"])}
ITEM_KEYS = {
    ("message", "user"): {"type", "id", "role", "content"}, ("message", "developer"): {"type", "id", "role", "content"},
    ("message", "assistant"): {"type", "id", "role", "content", "phase", "status"},
    ("additional_tools", "developer"): {"type", "id", "role", "tools"},
    ("reasoning", None): {"type", "id", "summary", "encrypted_content", "content"},
    ("function_call", None): {"type", "id", "call_id", "name", "arguments", "namespace", "status"},
    ("function_call_output", None): {"type", "id", "call_id", "output"},
    ("custom_tool_call", None): {"type", "id", "call_id", "name", "input", "status"},
    ("custom_tool_call_output", None): {"type", "id", "call_id", "output"},
    ("tool_search_call", None): {"type", "id", "call_id", "status", "execution", "arguments"},
    ("tool_search_output", None): {"type", "id", "call_id", "status", "execution", "tools"},
}
PART_KEYS = {"input_text": {"type", "text"}, "output_text": {"type", "text", "annotations"}, "summary_text": {"type", "text"},
             "reasoning_text": {"type", "text"}}
TOOL_KEYS = {"function": {"type", "name", "description", "parameters", "strict", "defer_loading"},
             "custom": {"type", "name", "description", "format"}, "namespace": {"type", "name", "description", "tools"},
             "tool_search": {"type", "description", "execution", "parameters"}}


def _parts(parts, where: str) -> str | None:
    """本文の部品（input_text など文字だけのもの）だけか。"""
    for part in parts if isinstance(parts, list) else [None]:
        if not isinstance(part, dict) or part.get("type") not in PART_KEYS or set(part) - PART_KEYS[part["type"]] \
                or not isinstance(part.get("text"), str):
            return f"{where} に知らない部品"
    return None


def _tools(tools, where: str) -> str | None:
    """道具の定義が function・custom・namespace（中も同じ）・手元で動く tool_search だけか。"""
    for t in tools if isinstance(tools, list) else [None]:
        kind = t.get("type") if isinstance(t, dict) else None
        if kind not in TOOL_KEYS or set(t) - TOOL_KEYS[kind]:
            return f"{where} に知らない道具（{kind}）"
        if kind == "tool_search" and t.get("execution") != "client":
            return f"{where} に手元で動かない tool_search"
        if kind == "namespace" and (why := _tools(t.get("tools"), where)):
            return why
    return None


def _item(it) -> str | None:
    kind = (it.get("type"), it.get("role")) if isinstance(it, dict) else None
    if kind not in ITEM_KEYS or set(it) - ITEM_KEYS[kind]:
        return f"知らない入力の項目（{kind}）"
    if "content" in it and not (kind[0] == "reasoning" and it["content"] is None) and (why := _parts(it["content"], kind[0])):
        return why
    if kind[0] == "reasoning" and it.get("summary") and (why := _parts(it["summary"], "reasoning")):
        return why
    if kind[0].endswith("_output") and kind[0] != "tool_search_output" and not isinstance(it.get("output"), str) \
            and (why := _parts(it.get("output"), kind[0])):
        return why
    if kind[0].startswith("tool_search") and it.get("execution") != "client":
        return "手元で動かない tool_search"
    if "tools" in it and (why := _tools(it["tools"], kind[0])):
        return why
    return None


def refuse_reason(body: dict) -> str | None:
    """送ってよい形（許可リスト）でなければ理由を返す。"""
    if set(body) - TOP_KEYS:
        return f"知らない欄（{', '.join(sorted(set(body) - TOP_KEYS))}）"
    for key, allowed in FIXED.items():
        if body.get(key) not in allowed and not (key == "include" and key not in body):
            return f"{key} の値が送ってよい値でない"
    for key, allowed in (("reasoning", {"effort", "context", "summary"}), ("text", {"format", "verbosity"})):
        if key in body and not (isinstance(body[key], dict) and set(body[key]) <= allowed):
            return f"{key} に知らない欄"
    if not isinstance(body.get("input"), list):
        return "input が項目の並びでない"
    for it in body["input"]:
        if why := _item(it):
            return why
    return _tools(body["tools"], "tools") if "tools" in body else None


def open_relay(stack, budget: tuple, key: str, run_dir: Path) -> "Relay":
    """中継を起こして `stack` に載せる（終わりに止める）。`budget` は (単価, 線, 数え器, 単価の出どころ)。"""
    import certifi
    prices, limits, counter, note = budget
    relay = stack.enter_context(Relay(prices, limits, key, run_dir, certifi.where(), counter))
    relay.price_note = note
    print(f"[cost] 中継 {relay.base_url}・線 ${limits['budget']:.2f}・1 問の上限 ${limits['question_max']:.2f}・"
          f"出力の上限 {limits['output_cap']}", flush=True)
    return relay


class Relay:
    """中継の本体。`begin_question`／`end_question` で 1 問を区切り、`can_start` で次の問いの可否を答える。"""

    def __init__(self, prices: dict, limits: dict, key: str, run_dir: Path, ca_file: str, count_tokens, upstream=None):
        if not isinstance(key, str) or not re.fullmatch(r"[\x21-\x7e]+", key):
            raise SystemExit("[NG ] 鍵の形が正しくありません（空白・制御文字・ASCII 以外の文字を含むか空）")
        self.prices, self.limits, self._key, self.count_tokens = prices, limits, key, count_tokens
        self.price_note = {}
        self.token = "sk-relay-" + secrets.token_urlsafe(32)
        self.log_path = run_dir / "relay.jsonl"
        self.upstream = upstream or (*UPSTREAM, ssl.create_default_context(cafile=ca_file))
        self.server_pem, self.ca_bundle = make_tls(run_dir, ca_file)
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()   # 上流への送信を 1 本ずつにする錠（予約→送信→応答の最後まで→確定を、この錠の中で行う）
        self.committed, self.inflight, self.q_committed, self.q_inflight = 0.0, {}, 0.0, {}
        self.seq, self.refused, self.halted, self.httpd = 0, 0, None, None

    def __enter__(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.server_pem)
        self.httpd = _Server(("127.0.0.1", 0), _handler(self))
        self.httpd.relay = self
        self.httpd.daemon_threads = True
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base_url = f"https://127.0.0.1:{self.httpd.server_address[1]}/v1"
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    def spent(self) -> float:
        """確定した費用 ＋ 通している最中の要求の最悪額。"""
        with self.lock:
            return self.committed + sum(self.inflight.values())

    def can_start(self) -> str | None:
        if self.halted:
            return f"中継が止まっているので次の問いを始めません（{self.halted}）"
        left = self.limits["budget"] - self.spent()
        return None if left >= self.limits["question_max"] else \
            f"残りの予算 ${left:.3f} が 1 問の上限 ${self.limits['question_max']:.3f} より小さいので次の問いを始めません"

    def begin_question(self) -> None:
        with self.lock:
            self.q_committed, self.q_inflight = 0.0, {}

    def end_question(self) -> dict:
        with self.lock:
            return {"usd": round(self.q_committed + sum(self.q_inflight.values()), 6), "inflight": len(self.q_inflight)}

    def reserve(self, model: str, input_bound: int, estimate: int) -> tuple[int | None, float, str | None]:
        """最悪額（入力の上限 input_bound＝本文のバイト数・暗号化を含むときは比から出した値）を押さえる。入力の見積もりが割り増しの手前の線を超える・線か 1 問の上限を超えるなら
        押さえずに理由を返す。"""
        price = self.prices.get(model)
        if price is None:
            return None, 0.0, f"単価を確かめていないモデル {model}"
        if estimate > LONG_GATE:
            return None, 0.0, f"入力の見積もり {estimate} トークンが {LONG_GATE}（長い入力の割り増しの境の手前）を超える"
        worst = price.worst(input_bound, self.limits["output_cap"])
        with self.lock:
            if self.halted:
                return None, worst, f"中継が止まっている（{self.halted}）"
            if self.committed + sum(self.inflight.values()) + worst > self.limits["budget"]:
                return None, worst, "線を超える"
            if self.q_committed + sum(self.q_inflight.values()) + worst > self.limits["question_max"]:
                return None, worst, "1 問の上限を超える"
            self.seq += 1
            self.inflight[self.seq] = self.q_inflight[self.seq] = worst
            return self.seq, worst, None

    def halt(self, why: str) -> None:
        """以後の要求を全部断る。"""
        with self.lock:
            self.halted = self.halted or why

    def commit(self, seq: int, usd: float, halt: str | None = None) -> None:
        with self.lock:
            self.inflight.pop(seq, None)
            in_q = self.q_inflight.pop(seq, None) is not None
            self.committed += usd
            self.q_committed += usd if in_q else 0.0
            self.halted = self.halted or halt

    def log(self, row: dict) -> None:
        with self.lock, open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def summary(self) -> dict:
        with self.lock:
            return {**self.price_note, "budget_usd": self.limits["budget"], "question_max_usd": self.limits["question_max"],
                    "max_output_tokens": self.limits["output_cap"], "spent_estimate_usd": round(self.committed + sum(self.inflight.values()), 6),
                    "requests": self.seq, "refused": self.refused, "inflight": len(self.inflight), "halted": self.halted}


class _Server(http.server.ThreadingHTTPServer):
    """中継の待ち受け。守ること: 中継のスレッドの例外は値（鍵を含みうる）を出さず、型の名前だけを記録する。"""
    daemon_threads = True

    def handle_error(self, request, client_address):
        self.relay.log({"seq": None, "error": type(sys.exc_info()[1]).__name__})


def _handler(relay: Relay):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            pass

        def _plain(self, status: int, msg: str, extra: dict | None = None) -> None:
            data = json.dumps({"error": {"message": f"answer-eval relay: {msg}", "type": "invalid_request_error",
                                         "code": "relay_refused"}}, ensure_ascii=False).encode()
            self.send_response(status)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._serve()

        def do_POST(self):
            self._serve()

        def _serve(self) -> None:
            """入口: 合言葉・メソッドとパスの組・本文の許可リスト・最悪額の押さえを通ったものだけを転送する。"""
            with relay.send_lock:   # 守ること: 確定が済むまで次の要求を予約も送信もしない（止まったあとの要求は予約で断られる）
                admitted = _admit(self, relay)
                if len(admitted) == 2:
                    return self._plain(*admitted)
                _forward(self, relay, *admitted)

    return Handler


def _admit(h, relay: Relay):
    """① 合言葉 ② メソッドとパスの組 ③ 本文の許可リスト ④ 出力の上限と Standard を入れて最悪額を押さえる。
    通れば (送る本文, 番号, (モデル, 最悪額, 入力の上限))、断るなら (status, 理由)。"""
    got = h.headers.get("Authorization", "")
    if not hmac.compare_digest(got.encode(), f"Bearer {relay.token}".encode()):
        return 401, "合言葉が違う"
    if (h.command, h.path) not in ROUTES:
        with relay.lock:
            relay.refused += 1
        relay.log({"seq": None, "refused": f"転送しない送り先（{h.command}）"})
        return 404, "転送しない送り先"
    if h.command == "GET":
        return b"", None, None
    if h.headers.get("Transfer-Encoding") or h.headers.get("Content-Encoding"):
        return 400, "通さない形の要求"
    try:
        body = json.loads(h.rfile.read(int(h.headers.get("Content-Length") or 0)))
    except ValueError:
        body = None
    why = refuse_reason(body) if isinstance(body, dict) else "本文が JSON の object でない"
    if not why:
        cap = relay.limits["output_cap"]
        body["max_output_tokens"] = min(cap, body["max_output_tokens"]) if isinstance(body.get("max_output_tokens"), int) else cap
        body["service_tier"] = "default"
        text = json.dumps(body, ensure_ascii=False)
        raw, estimate = text.encode(), input_bound(relay.count_tokens(text))
        bound = input_tokens_bound(body, len(raw))
        seq, worst, why = relay.reserve(str(body.get("model")), bound, estimate)
    if why:
        with relay.lock:
            relay.refused += 1
        relay.log({"seq": None, "model": body.get("model") if isinstance(body, dict) else None, "refused": why})
        return 400, f"送りませんでした（{why}）"
    return raw, seq, (str(body.get("model")), worst, bound)


def _forward(h, relay: Relay, raw: bytes, seq: int | None, priced) -> None:
    """上流へ送り、200 の応答だけを本文ごと子へ返し（ヘッダは許可したものだけ）、200 以外は決まった文に置き換えて返す。
    最後に出口（`_settle`）で確定する。"""
    host, port, ctx = relay.upstream
    out = {"sent": False, "status": None, "usage": None, "complete": False}
    try:
        max_out = json.loads(raw).get("max_output_tokens") if raw else None
    except ValueError:
        max_out = None
    replied, alive, events, settled = False, True, _Sse(max_out), seq is None

    def settle() -> None:
        """子へ誤りを返す・応答を閉じる前に確定（と停止）を済ませる。1 回だけ。"""
        nonlocal settled
        if not settled:
            settled = True
            _settle(relay, seq, priced, out)
    try:
        conn = http.client.HTTPSConnection(host, port, context=ctx, timeout=600) if ctx else \
            http.client.HTTPConnection(host, port, timeout=600)
        conn.response_class = _Response
        conn.connect()
        headers = {**{k: v for k, v in h.headers.items() if k.lower() not in _DROP},
                   "Authorization": f"Bearer {relay._key}", "Accept-Encoding": "identity"}
        with relay.lock:   # 守ること: 止まっていないかの確認と request() は同じ錠の中（halt() は接続している間も外から呼ばれうる）
            stopped = relay.halted
            if not stopped:
                out["sent"] = True   # ここから先の失敗は、届いたかもしれないので最悪額で確定する
                conn.request(h.command, h.path, body=raw or None, headers=headers)
        if stopped:
            h._plain(400, f"送りませんでした（中継が止まっている: {stopped}）")
            replied = True
            return
        resp = conn.getresponse()
        out["status"] = resp.status
        ok = resp.status == 200
        sse = ok and "text/event-stream" in (resp.getheader("Content-Type") or "")
        if ok:
            h.send_response(200)
            for k, v in resp.getheaders():
                if k.lower() in RESP_HEADERS:
                    h.send_header(k, v)
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            replied = True
        while chunk := resp.read1(65536):
            if sse:
                events.feed(chunk)
            if ok and alive:
                try:
                    h.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                except OSError:
                    alive = False
        whole = resp.ended if resp.chunked else (resp.getheader("Content-Length") is not None and not resp.length)
        if not whole or (sse and not events.closed()):   # 守ること: 最後まで受けたと確かめられない応答は usage で確定しない
            raise http.client.IncompleteRead(b"")
        out["usage"], out["complete"] = events.usage, True
        settle()
        if ok and alive:
            h.wfile.write(b"0\r\n\r\n")
        elif not ok:
            retry = resp.getheader("Retry-After") or ""
            replied = True
            h._plain(resp.status, f"上流が {resp.status} を返した", {"Retry-After": retry} if retry.isdigit() else {})
    except Exception as e:   # 守ること: 例外の値は記録しない（鍵を含みうる）
        h.close_connection = True
        relay.log({"seq": seq, "error": type(e).__name__})
        settle()
        if not replied:
            try:
                h._plain(502, f"上流と通信できない（{type(e).__name__}）")
            except Exception:
                pass
    finally:
        settle()


class _Response(http.client.HTTPResponse):
    """チャンクの終わり（最後のチャンクの後の空行）まで受けたかを `ended` に残す応答。"""
    ended = False

    def _read_and_discard_trailer(self):
        for _ in range(100):
            line = self.fp.readline(65537)
            if not line:
                return
            if line in (b"\r\n", b"\n"):
                self.ended = True
                return


class _Sse:
    """SSE を空行で区切ったイベントごとに解き、type が response.completed のイベントの usage だけを拾う。"""

    def __init__(self, max_output: int | None = None):
        self.buf, self.data, self.usage, self.max_output = b"", [], None, max_output

    def feed(self, chunk: bytes) -> None:
        self.buf += chunk
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            line = line.rstrip(b"\r")
            if not line:
                if self.data:
                    self._event(b"\n".join(self.data))
                self.data = []
            elif line.startswith(b"data:"):
                self.data.append(line[5:].removeprefix(b" "))

    def closed(self) -> bool:
        """最後のイベントまで空行で閉じたか（書きかけの行・イベントが残っていないか）。"""
        return not self.buf.strip() and not self.data

    def _event(self, data: bytes) -> None:
        try:
            obj = json.loads(data)
        except ValueError:
            return
        if isinstance(obj, dict) and obj.get("type") == "response.completed":
            self.usage = usage_of(obj.get("response"), self.max_output)


def _settle(relay: Relay, seq: int, priced, out: dict) -> None:
    """出口: 要求を確定する唯一の所。送っていない → 0。上流の通信が正常に終わったときだけ、推論の前の断り → 0・usage → その費用。
    それ以外（どの例外・途中で切れた・usage が読めない・上流の誤り）は最悪額で確定し、中継を止める。"""
    model, worst, bound = priced
    halt, status, usage = None, out["status"], out["usage"]
    if not out["sent"]:
        usd, how = 0.0, "送っていない"
    elif out["complete"] and status in FREE_REJECTS:
        usd, how = 0.0, "推論の前に断られた"
    elif out["complete"] and status == 200 and usage is not None:
        try:
            usd, how = relay.prices[model].cost(*usage), "usage"
            if not math.isfinite(usd):
                raise ValueError("費用が有限でない")
        except Exception:   # 守ること: 費用の計算の失敗（桁あふれなど）も「分からない」＝最悪額で確定して止める
            usd, how, halt = worst, "最悪額（費用を計算できない）", "usage から費用を計算できなかった"
        if halt is None and usd > worst + 1e-12:
            halt = "usage が最悪額を超えた（入力の上限の見積もりが崩れた）"
        elif halt is None and usage[0] > bound:
            halt = f"usage の入力 {usage[0]} が入力の上限（本文のバイト数 {bound}）を超えた"
    else:
        usd, how = worst, "最悪額（usage が読めない・切れた・上流の誤り）"
        halt = "usage が読めない応答があった（費用が判断できないので止める）"
    relay.commit(seq, usd, halt)
    relay.log({"seq": seq, "model": model, "status": status, "input_bound": bound, "worst_usd": round(worst, 6), "usd": round(usd, 6), "how": how,
               "usage": dict(zip(("input", "cached", "output"), usage)) if usage else None})
