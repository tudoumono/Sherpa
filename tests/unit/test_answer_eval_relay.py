"""OpenAI の有料の測定の中継（scripts/bench/answer_eval_relay.py）: 線の直前の要求を送らない・usage の無い応答や途中で切れた応答を
最悪額で確定する・同時の要求・上流の誤り・鍵が記録に出ないことを固定する（外部境界＝OpenAI を手元の偽の上流にする）。"""
from __future__ import annotations

import http.client
import http.server
import importlib.util
import json
import math
import ssl
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import certifi
import pytest

from _fake_bin import write_fake

ROOT = Path(__file__).resolve().parents[2]
REAL_KEY = "sk-real-test-key-0123456789"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"bench_{name}", ROOT / "scripts" / "bench" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


aeb = _load("answer_eval_budget")
aer = _load("answer_eval_relay")
PRICES, TABLE = aeb.load_prices()
MODEL = "gpt-6-luna"


def _sse(usage: dict | None, cut: bool = False) -> bytes:
    events = [{"type": "response.created", "response": {"id": "r"}}, {"type": "response.output_text.delta", "delta": "x"}]
    if usage is not None and not cut:
        events.append({"type": "response.completed", "response": {"id": "r", "usage": usage}})
    data = b"".join(b"event: %s\ndata: %s\n\n" % (e["type"].encode(), json.dumps(e).encode()) for e in events)
    return data


def _usage(i, c=0, o=10):
    return {"input_tokens": i, "input_tokens_details": {"cached_tokens": c}, "output_tokens": o, "total_tokens": i + o}


class Upstream:
    """偽の OpenAI。`plan` の順に応答する（status・本文・途中で切るか・待つ Event）。受けた要求を `seen` に残す。"""

    def __init__(self):
        self.plan, self.seen, self.active, self.max_active = [], [], 0, 0
        self._lock = threading.Lock()
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.seen.append({"auth": self.headers.get("Authorization"), "body": json.loads(body)})
                status, data, cut, gate, *extra = outer.plan.pop(0)
                with outer._lock:
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                try:
                    self._answer(status, data, cut, gate, extra)
                finally:
                    with outer._lock:
                        outer.active -= 1

            def _answer(self, status, data, cut, gate, extra):
                if gate is not None:
                    gate.wait(5)
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
                for k, v in (extra[0] if extra else {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data) * (2 if cut else 1)))
                self.end_headers()
                late = extra[1] if len(extra) > 1 else None   # 応答の最後の 1 バイトだけ、この Event まで送らない（HTTP の終わりを待たせる）
                self.wfile.write(data[:-1] if late else data)
                self.wfile.flush()
                if late:
                    late.wait(5)
                    self.wfile.write(data[-1:])
                    self.wfile.flush()
                if cut:
                    self.close_connection = True

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addr = ("127.0.0.1", self.httpd.server_address[1], None)


@pytest.fixture
def up():
    u = Upstream()
    yield u
    u.httpd.shutdown()


def _bytes(text: str) -> int:
    """偽の数え器（1 バイト＝1 トークン）。"""
    return len(text.encode())


def _relay(tmp_path, upstream, budget=1.0, question_max=1.0, output_cap=1000, counter=_bytes):
    limits, why = aeb.check_limits(MODEL, PRICES, TABLE, budget, question_max, output_cap)
    assert why is None
    return aer.Relay(PRICES, limits, REAL_KEY, tmp_path, certifi.where(), counter, upstream=upstream)


def _post(relay, body: dict, token: str | None = None, method: str = "POST", path: str = "/v1/responses",
          settle: bool = True) -> tuple[int, bytes]:
    """中継へ送る。`settle` なら中継が確定し終わる（通している最中の要求が 0 になる）まで待つ。"""
    try:
        return _send(relay, body, token, method, path)
    finally:
        for _ in range(300 if settle else 0):
            if not relay.summary()["inflight"]:
                break
            threading.Event().wait(0.01)


def _send(relay, body, token, method, path) -> tuple[int, bytes]:
    ctx = ssl.create_default_context(cafile=str(relay.ca_bundle))
    c = http.client.HTTPSConnection("127.0.0.1", relay.httpd.server_address[1], context=ctx, timeout=10)
    try:
        c.request(method, path, body=json.dumps(body) if method == "POST" else None,
                  headers={"Authorization": f"Bearer {token or relay.token}", "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, r.read()
    except (OSError, http.client.HTTPException):
        return -1, b""
    finally:
        c.close()


def _worst(relay, body: dict) -> float:
    raw = json.dumps({**body, "max_output_tokens": relay.limits["output_cap"], "service_tier": "default"}, ensure_ascii=False).encode()
    return PRICES[MODEL].worst(len(raw), relay.limits["output_cap"])


def _msg(text: str) -> list:
    return [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}]


BODY = {"model": MODEL, "input": _msg("q"), "stream": True, "store": False, "tool_choice": "auto",
        "include": ["reasoning.encrypted_content"]}


def test_usage_is_priced_key_is_swapped_and_never_logged(tmp_path, up):
    up.plan.append((200, _sse(_usage(5000, c=1000, o=200)), False, None))
    with _relay(tmp_path, up.addr) as relay:
        status, data = _post(relay, BODY)
        assert status == 200 and b"response.completed" in data
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(PRICES[MODEL].cost(5000, 1000, 200), abs=1e-6)
        assert up.seen[0]["auth"] == f"Bearer {REAL_KEY}" and up.seen[0]["body"]["max_output_tokens"] == 1000
        log = relay.log_path.read_text(encoding="utf-8")
        assert REAL_KEY not in log and relay.token not in log and '"q"' not in log


def test_request_that_could_cross_the_line_is_not_sent(tmp_path, up):
    with _relay(tmp_path, up.addr, budget=0.0004, question_max=0.0004) as relay:
        assert _worst(relay, BODY) > 0.0004
        status, data = _post(relay, BODY)
        assert status == 400 and "線を超える".encode() in data
        assert up.seen == [] and relay.summary()["spent_estimate_usd"] == 0 and relay.summary()["refused"] == 1


def test_question_cap_and_start_check(tmp_path, up):
    up.plan.append((200, _sse(None), False, None))
    with _relay(tmp_path, up.addr, budget=1.0, question_max=1.0) as relay:
        worst = _worst(relay, BODY)
        relay.limits["question_max"] = worst * 1.5
        relay.begin_question()
        assert _post(relay, BODY)[0] == 200                 # usage の無い応答 → 最悪額で確定
        assert relay.end_question()["usd"] == pytest.approx(worst, abs=1e-6)
        relay.halted = None                                 # usage 無しで止まった後の、1 問の上限の判定だけを見る
        status, data = _post(relay, BODY)
        assert status == 400 and "1 問の上限".encode() in data and len(up.seen) == 1
        relay.committed = 1.0 - worst
        assert "始めません" in relay.can_start()


def test_cut_stream_and_upstream_errors_are_not_counted_as_zero(tmp_path, up):
    up.plan += [(200, _sse(_usage(10, o=5), cut=True), True, None), (500, b'{"error":{}}', False, None), (429, b'{"error":{}}', False, None)]
    for expect, spent_worsts in ((None, 1), (500, 1), (429, 0)):   # 切れた・上流の誤りは最悪額で確定して中継を止める・推論の前の断りは 0
        with _relay(tmp_path, up.addr, budget=1.0, question_max=1.0) as relay:
            worst = _worst(relay, BODY)
            status = _post(relay, BODY)[0]
            assert expect is None or status == expect
            assert relay.summary()["spent_estimate_usd"] == pytest.approx(spent_worsts * worst, abs=1e-6)
            assert bool(relay.halted) is bool(spent_worsts) and relay.summary()["inflight"] == 0


BAD_USAGES = [
    {"input_tokens": 0, "output_tokens": 0, "total_tokens": "10000"},                       # 合計が文字列
    {"input_tokens": 100, "output_tokens": 10, "total_tokens": 10000},                     # 内訳と合計が合わない
    {"input_tokens": 100, "output_tokens": 10},                                            # 合計が無い
    {"input_tokens": -5, "output_tokens": 10, "total_tokens": 5},                          # 負
    {"input_tokens": 100.0, "output_tokens": 10, "total_tokens": 110},                     # 型が違う
    {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "input_tokens_details": {"cached_tokens": "5"}},
    {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110, "input_tokens_details": {"cached_tokens": 101}},
]


@pytest.mark.parametrize("bad", BAD_USAGES)
def test_inconsistent_usage_is_settled_at_worst_and_halts(tmp_path, up, bad):
    up.plan.append((200, _sse(bad), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        worst = _worst(relay, BODY)
        assert _post(relay, BODY)[0] == 200
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6) and relay.halted
        assert _post(relay, BODY)[0] == 400 and len(up.seen) == 1


def _wait_for(cond, n=300):
    for _ in range(n):
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_requests_reach_upstream_one_at_a_time(tmp_path, up):
    gate = threading.Event()
    up.plan += [(200, _sse(_usage(10, o=5)), False, gate), (200, _sse(_usage(10, o=5)), False, None)]
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        threads = [threading.Thread(target=_post, args=(relay, BODY)) for _ in range(2)]
        threads[0].start()
        assert _wait_for(lambda: len(up.seen) == 1)
        threads[1].start()
        time.sleep(0.3)
        assert len(up.seen) == 1                            # 2 本目は 1 本目の確定まで上流へ出ない
        gate.set()
        for t in threads:
            t.join(10)
        assert len(up.seen) == 2 and up.max_active == 1


def test_queued_request_is_not_sent_after_the_relay_halts(tmp_path, up):
    gate = threading.Event()
    up.plan += [(200, _sse(None), False, gate)]          # usage の無い応答＝止まる
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        results = []
        threads = [threading.Thread(target=lambda: results.append(_post(relay, BODY, settle=False)[0])) for _ in range(2)]
        threads[0].start()
        assert _wait_for(lambda: len(up.seen) == 1)
        threads[1].start()
        time.sleep(0.3)
        gate.set()
        for t in threads:
            t.join(10)
        assert sorted(results) == [200, 400] and len(up.seen) == 1 and relay.halted


def test_next_request_waits_for_the_end_of_the_response_before_it_is_settled(tmp_path, up):
    late = threading.Event()
    up.plan += [(200, _sse(None), False, None, {}, late)]   # response.completed に usage が無く、HTTP の終わりが遅い
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        first = threading.Thread(target=_post, args=(relay, BODY, None, "POST", "/v1/responses", False))
        first.start()
        assert _wait_for(lambda: len(up.seen) == 1)
        second = []
        t2 = threading.Thread(target=lambda: second.append(_post(relay, BODY, settle=False)[0]))
        t2.start()
        time.sleep(0.3)
        assert len(up.seen) == 1                            # 確定の前に 2 本目は上流へ出ない
        late.set()
        first.join(10)
        t2.join(10)
        assert second == [400] and len(up.seen) == 1 and relay.halted


def test_infinite_cost_is_settled_at_worst_and_halts(tmp_path, up):
    big = 17 * 10**307                                     # 例外は出ないが、費用が inf になる
    up.plan.append((200, _sse({"input_tokens": big, "output_tokens": 0, "total_tokens": big}), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        relay.prices = {MODEL: aeb.Price(5.0, 0.5, 30.0, None, 272000)}   # 入力の単価が 1 ドルより大きければ int の上限近くで inf になる
        worst = relay.prices[MODEL].worst(len(json.dumps({**BODY, "max_output_tokens": 1000, "service_tier": "default"}).encode()), 1000)
        assert _post(relay, BODY)[0] == 200
        spent = relay.summary()["spent_estimate_usd"]
        assert math.isfinite(spent) and spent == pytest.approx(worst, abs=1e-6) and relay.halted


class SlowHandshakeUpstream:
    """TLS の握手を `release` まで待たせる偽の上流（接続の後・要求を送る前に、中継の外から halt() を呼ぶ窓を作る）。要求を受けたら `got` を立てる。"""

    def __init__(self, relay):
        import socket
        self.release, self.got, self.read_gate = threading.Event(), threading.Event(), threading.Event()
        self.read_gate.set()   # 握手の後、要求を読み始めるのを待たせたいときだけ clear する
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(relay.server_pem)
        self.addr = ("127.0.0.1", self.sock.getsockname()[1], ssl.create_default_context(cafile=str(relay.ca_bundle)))
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
            self.release.wait(5)
            tls = self.ctx.wrap_socket(conn, server_side=True)
            self.read_gate.wait(5)
            if tls.recv(1):
                self.got.set()
            tls.close()
        except OSError:
            pass


def test_halt_while_connecting_stops_the_send(tmp_path):
    with _relay(tmp_path, ("127.0.0.1", 9, None), budget=1000.0, question_max=1000.0) as relay:
        slow = SlowHandshakeUpstream(relay)
        relay.upstream = slow.addr
        result = []
        t = threading.Thread(target=lambda: result.append(_post(relay, BODY, settle=False)[0]))
        t.start()
        time.sleep(0.3)
        relay.halt("問いの時間切れ")                          # 接続している最中に外から止める
        slow.release.set()
        t.join(10)
        assert result == [400] and not slow.got.wait(0.5)
        assert relay.summary()["spent_estimate_usd"] == 0 and relay.summary()["inflight"] == 0


def test_halt_cannot_land_between_the_check_and_the_send(tmp_path):
    """送る直前の確認と request() は同じ錠の中＝送っている最中に呼んだ halt() は、送り終わるまで割り込めない。"""
    with _relay(tmp_path, ("127.0.0.1", 9, None), budget=1000.0, question_max=1000.0, counter=lambda _t: 10) as relay:
        slow = SlowHandshakeUpstream(relay)
        slow.read_gate.clear()                               # 握手の後は読まない＝大きな本文の送信が詰まる
        relay.upstream = slow.addr
        slow.release.set()
        big = {**BODY, "input": _msg("a" * 24_000_000)}
        t = threading.Thread(target=lambda: _post(relay, big, settle=False))
        t.start()
        time.sleep(0.5)                                      # 確認は済み、request() が詰まっている
        halted = threading.Thread(target=relay.halt, args=("問いの時間切れ",))
        halted.start()
        halted.join(0.3)
        assert halted.is_alive() and not relay.halted        # 確認と送信の間にも、送信の最中にも割り込めない
        slow.read_gate.set()                                 # 読み始めて閉じる＝送信が終わり、錠が離れる
        halted.join(10)
        t.join(30)
        assert not halted.is_alive() and relay.halted


def test_usage_output_above_max_output_tokens_is_settled_at_worst_and_halts(tmp_path, up):
    up.plan.append((200, _sse(_usage(100, o=1001)), False, None))   # 送った max_output_tokens は 1000
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        worst = _worst(relay, BODY)
        assert _post(relay, BODY)[0] == 200
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6) and relay.halted


def test_cost_overflow_is_settled_at_worst_and_halts(tmp_path, up):
    huge = {"input_tokens": 10**400, "output_tokens": 0, "total_tokens": 10**400}
    up.plan.append((200, _sse(huge), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        worst = _worst(relay, BODY)
        assert _post(relay, BODY)[0] == 200
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6) and relay.halted
        assert _post(relay, BODY)[0] == 400 and len(up.seen) == 1


def test_unreachable_upstream_is_free_and_answers_502(tmp_path):
    import socket
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", 9), timeout=2).close()   # 特権のポート＝ほかの試験が待ち受けない
    with _relay(tmp_path, ("127.0.0.1", 9, None)) as relay:
        assert _post(relay, BODY)[0] == 502
        assert relay.summary()["spent_estimate_usd"] == 0 and relay.summary()["inflight"] == 0


def test_wrong_token_and_unboundable_requests_are_refused(tmp_path, up):
    with _relay(tmp_path, up.addr) as relay:
        assert _post(relay, BODY, token="sk-other")[0] == 401
        for extra in ({"previous_response_id": "resp_1"}, {"tools": [{"type": "web_search"}]},
                      {"input": [{"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": "https://x/y.png"}]}]},
                      {"model": "codex-auto-review"}):
            assert _post(relay, {**BODY, **extra})[0] == 400
        assert up.seen == [] and relay.summary()["spent_estimate_usd"] == 0


# 固定版の Codex の `codex debug models` の slug。守ること: scripts/install/codex-version.env の版を上げるとき、同じ版で作り直す。
CODEX_CATALOG_VERSION = "0.177.4"
CODEX_CATALOG_MODELS = {
    "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra",
    "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna",
    "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-daybreak-blue-latest", "gpt-daybreak-red-latest", "gpt-5.5", "codex-auto-review",
}


def test_price_table_covers_pinned_codex_catalog_and_aliases():
    pin = (ROOT / "scripts" / "install/codex-version.env").read_text(encoding="utf-8")
    assert f'CODEX_PIN_VERSION="{CODEX_CATALOG_VERSION}"' in pin
    assert TABLE["codex_catalog_version"] == CODEX_CATALOG_VERSION
    assert set(TABLE["models"]) | set(TABLE["unpriced"]) == CODEX_CATALOG_MODELS
    assert PRICES["gpt-5.5-2026-04-23"] == PRICES["gpt-5.5"]
    p = PRICES["gpt-5.6-sol"]
    assert p.cost(1000, 0, 0) == pytest.approx(1000 * 12.5 / 1e6) and p.worst(1000, 10) == pytest.approx((1000 * 12.5 + 10 * 30) / 1e6)


def test_openai_run_needs_line_question_cap_and_a_sendable_model():
    ae = _load("answer_eval")
    args = SimpleNamespace(construct="codex_openai", budget_usd=6.0, question_max_usd=2.0, prices=str(aeb.PRICES_PATH),
                           model="gpt-5.5-2026-04-23", max_output_tokens=16000, env=[])
    assert ae._budget_limits(SimpleNamespace(**{**vars(args), "question_max_usd": None}))[1]
    assert "別名" in ae._budget_limits(SimpleNamespace(**{**vars(args), "model": "gpt-5.5"}))[1]
    assert "単価不明" in ae._budget_limits(SimpleNamespace(**{**vars(args), "model": "codex-auto-review"}))[1]
    assert "以下" in ae._budget_limits(SimpleNamespace(**{**vars(args), "question_max_usd": 7.0}))[1]
    assert ae._budget_limits(SimpleNamespace(**{**vars(args), "construct": "codex_ollama"})) == (None, None)
    pytest.importorskip("tiktoken")
    (_prices, limits, counter, note), why = ae._budget_limits(args)
    assert why is None and limits == {"budget": 6.0, "question_max": 2.0, "output_cap": 16000} and counter("日本語") > 0
    assert note == {"price_source": TABLE["aliases"]["gpt-5.5-2026-04-23"]["source"], "price_checked": "2026-12-16"}


def test_key_is_taken_out_of_the_parent_env_before_any_child_starts(tmp_path, monkeypatch):
    ae = _load("answer_eval")
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir()
    write_fake(fake, '#!/bin/sh\nif [ -n "$MEASURE_KEY" ]; then echo leaked; else echo clean; fi\n')
    monkeypatch.setenv("MEASURE_KEY", REAL_KEY)
    assert ae._take_key("MEASURE_KEY") == REAL_KEY
    assert "MEASURE_KEY" not in __import__("os").environ
    assert ae.codex_version(str(fake.parent), True).startswith("clean")


@pytest.mark.parametrize("extra", [
    {"service_tier": "flex"}, {"service_tier": "auto"},
    {"input": [{"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]}]},
    {"input": [{"type": "message", "role": "user", "content": [{"type": "input_file", "file_data": "data:application/pdf;base64,AAAA"}]}]},
])
def test_tier_and_embedded_files_are_refused_before_sending(tmp_path, up, extra):
    with _relay(tmp_path, up.addr) as relay:
        assert _post(relay, {**BODY, **extra})[0] == 400
        assert up.seen == []


def test_standard_tier_is_pinned_on_sent_requests(tmp_path, up):
    up.plan.append((200, _sse(_usage(10, o=5)), False, None))
    with _relay(tmp_path, up.addr) as relay:
        assert _post(relay, BODY)[0] == 200
        assert up.seen[0]["body"]["service_tier"] == "default"


def test_request_that_could_reach_long_context_is_refused(tmp_path, up):
    big = {**BODY, "input": _msg("x" * (PRICES[MODEL].long_over + 1))}
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        assert _post(relay, big)[0] == 400 and up.seen == []


def test_unconfirmed_stop_ends_the_run_and_refuses_later_requests(tmp_path, up):
    ae = _load("answer_eval")
    with _relay(tmp_path, up.addr) as relay:
        relay.begin_question()
        why = ae._question_settled(relay, {"status": "timeout"})
        assert why and relay.can_start() and _post(relay, BODY)[0] == 400 and up.seen == []
    with _relay(tmp_path, up.addr) as relay:
        relay.begin_question()
        assert ae._question_settled(relay, {"status": "answer"}) is None and relay.can_start() is None


def test_endpoint_is_restored_even_if_stopping_is_interrupted(tmp_path, monkeypatch):
    ae = _load("answer_eval")
    restored = []
    monkeypatch.setattr(ae, "_prepare_db", lambda *a: None)
    monkeypatch.setattr(ae, "_point_to_relay", lambda relay, saved: saved.update(before={"openai_base_url": None}))
    monkeypatch.setattr(ae, "_start", lambda *a: "起こせない")
    monkeypatch.setattr(ae, "_restore_endpoint", lambda relay, saved, problems: restored.append(saved.get("before")))

    def interrupted(ctx, problems):
        raise SystemExit(143)
    monkeypatch.setattr(ae, "_stop", interrupted)
    result = {"problems": [], "turns": []}
    with pytest.raises(SystemExit):
        ae._run_all({"relay": object(), "uid": "u", "run_dir": tmp_path}, {}, SimpleNamespace(), "", [], tmp_path, result,
                    lambda: {})
    assert restored == [{"openai_base_url": None}]


@pytest.mark.parametrize("tokens,sent", [(100_000, True), (226_666, True), (226_667, False)])
def test_long_context_gate_uses_token_estimate_with_margin(tmp_path, up, tokens, sent):
    assert aer.input_bound(100_000) == 107_000            # 100,000 × 1.05 ＋ 2,000
    assert aer.input_bound(226_666) == 240_000 and aer.input_bound(226_667) == 240_001
    up.plan.append((200, _sse(None), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0, counter=lambda _t: tokens) as relay:
        assert (_post(relay, BODY)[0] == 200) is sent and (len(up.seen) == 1) is sent


def test_worst_amount_uses_body_bytes_as_input_upper_bound(tmp_path, up):
    up.plan.append((200, _sse(None), False, None))       # usage の無い応答＝押さえた最悪額で確定
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0, counter=lambda _t: 10) as relay:
        raw = json.dumps({**BODY, "max_output_tokens": 1000, "service_tier": "default"}, ensure_ascii=False).encode()
        _post(relay, BODY)
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(PRICES[MODEL].worst(len(raw), 1000), abs=1e-6)


ENC_ITEM = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "gAAAA" * 400}
ENC_BODY = {**BODY, "input": _msg("q") + [ENC_ITEM]}


def _enc_worst(relay, body: dict) -> float:
    raw = json.dumps({**body, "max_output_tokens": relay.limits["output_cap"], "service_tier": "default"}, ensure_ascii=False).encode()
    return PRICES[MODEL].worst(math.ceil(len(raw) / 2.16 * 2), relay.limits["output_cap"])


def test_encrypted_reasoning_is_sent_at_ratio_bound(tmp_path, up):
    up.plan.append((200, _sse(None), False, None))     # usage 無し＝最悪額で確定（押さえた値が見える）
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0, counter=lambda _t: 10) as relay:
        status, _ = _post(relay, ENC_BODY)
        assert status == 200 and len(up.seen) == 1
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(_enc_worst(relay, ENC_BODY), abs=1e-6)
        assert _enc_worst(relay, ENC_BODY) < _worst(relay, ENC_BODY)   # バイト数そのままより小さい（比 2.16 の 2 倍）
    plain = {**BODY, "input": _msg("q") + [{"type": "reasoning", "id": "rs_1", "summary": [], "content": None}]}
    assert aer.refuse_reason(plain) is None


def test_encrypted_request_stops_before_sending_when_worst_exceeds_limit(tmp_path, up):
    with _relay(tmp_path, up.addr, budget=1.0, question_max=1.0) as relay:
        worst = _enc_worst(relay, ENC_BODY)
        relay.limits["budget"] = relay.limits["question_max"] = worst * 0.99
        status, _data = _post(relay, ENC_BODY)
        assert status == 400 and up.seen == [] and relay.summary()["spent_estimate_usd"] == 0


def test_response_without_usage_halts_the_relay(tmp_path, up):
    up.plan.append((200, _sse(None), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0) as relay:
        assert _post(relay, BODY)[0] == 200
        assert relay.halted and relay.summary()["spent_estimate_usd"] > 0
        assert _post(relay, BODY)[0] == 400 and len(up.seen) == 1
        assert relay.can_start()


def _japanese(n_bytes: int) -> str:
    """業務の文書らしい日本語の文を n_bytes（UTF-8）まで並べる（o200k で 1 トークンがおよそ 3.7 バイト）。"""
    phrases = ["業務の手順書を確認し、対象の帳票と項目の対応を整理します。", "夜間のバッチで作られるファイルの形式と、画面の入力の検査を比べました。",
               "設計書とソースが食い違う所は、ソースを正として報告します。", "変更の影響は、呼び出し元と共通の定義を順にたどって調べます。"]
    out, size, i = [], 0, 0
    while size < n_bytes:
        out.append(phrases[i % len(phrases)] + f"（{i}）")
        size += len(out[-1].encode())
        i += 1
    return "".join(out)


def test_long_japanese_body_is_sent_by_tokens_not_bytes(tmp_path, up):
    tiktoken = pytest.importorskip("tiktoken")
    enc = tiktoken.get_encoding("o200k_base")
    counter = aer.o200k_counter()
    ok = {**BODY, "input": _msg(_japanese(300_000))}
    too_long = {**BODY, "input": _msg(_japanese(1_050_000))}
    ok_text, long_text = json.dumps(ok, ensure_ascii=False), json.dumps(too_long, ensure_ascii=False)
    assert len(ok_text.encode()) > 300_000 and 70_000 < len(enc.encode(ok_text)) < 120_000
    assert len(enc.encode(long_text)) > 272_000
    up.plan.append((200, _sse(_usage(10, o=5)), False, None))
    with _relay(tmp_path, up.addr, budget=1000.0, question_max=1000.0, counter=counter) as relay:
        assert _post(relay, ok)[0] == 200 and len(up.seen) == 1
        assert _post(relay, too_long)[0] == 400 and len(up.seen) == 1


CODEX_REQUESTS = json.loads((ROOT / "tests" / "fixtures" / "answer_eval" / "codex_0.162.1_requests.json").read_text(encoding="utf-8"))


def _has_encrypted_reasoning(body: dict) -> bool:
    return any(it.get("type") == "reasoning" and it.get("encrypted_content") for it in body["input"])


def test_every_recorded_codex_request_shape_is_allowed_including_encrypted_reasoning():
    assert {b["model"] for b in CODEX_REQUESTS} == {"gpt-6-luna", "gpt-5.5-2026-04-23", "gpt-5.6-sol"}
    assert any(_has_encrypted_reasoning(b) for b in CODEX_REQUESTS)
    for body in CODEX_REQUESTS:
        assert aer.refuse_reason(json.loads(json.dumps(body))) is None


def _with_item(item):
    body = json.loads(json.dumps(next(b for b in CODEX_REQUESTS if not _has_encrypted_reasoning(b))))
    body["input"].append(item)
    return body


def _with_tool(tool):
    body = json.loads(json.dumps(next(b for b in CODEX_REQUESTS if b.get("tools"))))
    body["tools"].append(tool)
    return body


@pytest.mark.parametrize("body", [
    _with_item({"type": "item_reference", "id": "rs_1"}),
    _with_item({"id": "msg_1"}),
    _with_item({"type": "message", "role": "user", "content": [{"type": "input_text", "text": "x"}], "extra": 1}),
    _with_item({"type": "message", "role": "user", "content": [{"type": "input_file", "file_data": "data:x"}]}),
    _with_item({"type": "function_call_output", "call_id": "c", "output": [{"type": "input_image", "image_url": "data:x"}]}),
    _with_item({"type": "tool_search_call", "call_id": "c", "execution": "server", "arguments": {}}),
    _with_tool({"type": "shell", "environment": {"type": "container_auto"}}),
    _with_tool({"type": "web_search"}),
    _with_tool({"type": "function", "name": "f", "parameters": {}, "container": "x"}),
    {**CODEX_REQUESTS[0], "previous_response_id": "resp_1"},
    {**CODEX_REQUESTS[0], "background": True},
    {**CODEX_REQUESTS[0], "store": True},
    {**CODEX_REQUESTS[0], "service_tier": "flex"},
])
def test_any_unknown_shape_is_refused(body):
    assert aer.refuse_reason(json.loads(json.dumps(body))) is not None


def test_send_failure_after_connect_is_counted_at_worst(tmp_path):
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def close_at_once():
        conn, _ = srv.accept()
        conn.recv(1)                                   # 送信が始まってから切る
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
        conn.close()
    threading.Thread(target=close_at_once, daemon=True).start()
    big = {**BODY, "input": _msg("x" * 8_000_000)}
    with _relay(tmp_path, ("127.0.0.1", srv.getsockname()[1], None), budget=1000.0, question_max=1000.0,
                counter=lambda _t: 10) as relay:
        _post(relay, big)
        raw = json.dumps({**big, "max_output_tokens": 1000, "service_tier": "default"}, ensure_ascii=False).encode()
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(PRICES[MODEL].worst(len(raw), 1000), abs=1e-6)
    srv.close()


def test_run_lock_is_held_in_the_measure_db_across_checkouts(tmp_path, monkeypatch):
    ae = _load("answer_eval")
    psycopg = pytest.importorskip("psycopg")
    try:
        psycopg.connect(ae.ilc._dsn("postgres"), connect_timeout=2).close()
    except Exception:
        pytest.skip("PostgreSQL に届かない")
    with ae._db_lock("postgres"):
        monkeypatch.setattr(ae, "ROOT", tmp_path)          # 別の作業場所（worktree）からの run
        with pytest.raises(SystemExit):
            with ae._db_lock("postgres"):
                pass
    with ae._db_lock("postgres"):
        pass



def test_key_with_control_characters_is_refused_without_showing_it(tmp_path, up):
    limits, _ = aeb.check_limits(MODEL, PRICES, TABLE, 1.0, 1.0, 1000)
    with pytest.raises(SystemExit) as e:
        aer.Relay(PRICES, limits, REAL_KEY + "\n", tmp_path, certifi.where(), _bytes, upstream=up.addr)
    assert REAL_KEY not in str(e.value)


def test_any_error_inside_the_relay_is_logged_without_values_and_counted_at_worst(tmp_path, up, capfd, monkeypatch):
    real_request = http.client.HTTPConnection.request

    def boom(self, method, url, body=None, headers=None, **kw):
        if REAL_KEY in str(headers):                      # 中継から上流への送信だけ（試験の手元の送信は通す）
            raise ValueError(f"bad header {headers}")
        return real_request(self, method, url, body=body, headers=headers or {}, **kw)
    monkeypatch.setattr(http.client.HTTPConnection, "request", boom)
    with _relay(tmp_path, up.addr) as relay:
        worst = _worst(relay, BODY)
        _post(relay, BODY)
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6) and relay.summary()["inflight"] == 0
        logged = relay.log_path.read_text(encoding="utf-8")
    err = capfd.readouterr().err
    assert REAL_KEY not in err and REAL_KEY not in logged and "ValueError" in logged


def test_usage_then_cut_connection_is_counted_at_worst(tmp_path, up):
    up.plan.append((200, _sse(_usage(10, o=5)), True, None))     # usage を流した後に途中で切れる
    with _relay(tmp_path, up.addr) as relay:
        worst = _worst(relay, BODY)
        _post(relay, BODY)
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6)


@pytest.mark.parametrize("method,path", [("POST", "/v1/files"), ("POST", "/v1/responses/compact"), ("GET", "/v1/responses/r1"),
                                         ("GET", "/v1/files"), ("POST", "/v1/responses?x=1")])
def test_only_allowed_method_and_path_are_forwarded(tmp_path, up, method, path):
    with _relay(tmp_path, up.addr) as relay:
        status, _ = _post(relay, BODY, method=method, path=path)
        assert status in (403, 404) and up.seen == [] and relay.summary()["spent_estimate_usd"] == 0


@pytest.fixture
def settings_db(monkeypatch):
    """使い捨ての DB に全体設定の表だけを作り、SHERPA_PG_DSN をそこへ向ける（PostgreSQL に届かなければ飛ばす）。"""
    psycopg = pytest.importorskip("psycopg")
    ae = _load("answer_eval")
    name = f"answer_eval_restore_{uuid.uuid4().hex[:8]}"
    try:
        with psycopg.connect(ae.ilc._dsn("postgres"), autocommit=True, connect_timeout=2) as c:
            c.execute(f"CREATE DATABASE {name}")
    except Exception:
        pytest.skip("PostgreSQL に届かない")
    dsn = ae.ilc._dsn(name)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value JSONB, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                  "updated_by TEXT)")
    monkeypatch.setenv("SHERPA_PG_DSN", dsn)
    yield dsn
    with psycopg.connect(ae.ilc._dsn("postgres"), autocommit=True) as c:
        c.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


class FakeStore:
    """製品の全体設定の読み書き（外部境界）の代わりに、使い捨ての DB の表を直接読み書きする。`fail_after_write` で書いた直後に止める。"""

    def __init__(self, dsn: str, fail_after_write: bool = False):
        self.dsn, self.fail = dsn, fail_after_write

    def _read_system_settings_fresh(self):
        import psycopg
        with psycopg.connect(self.dsn) as c:
            return dict(c.execute("SELECT key, value FROM system_settings").fetchall())

    def set_system_settings(self, _uid, updates, secret_keys=None):
        import psycopg
        from psycopg.types.json import Json
        with psycopg.connect(self.dsn) as c:
            for k, v in updates.items():
                if v is None:
                    c.execute("DELETE FROM system_settings WHERE key = %s", (k,))
                else:
                    c.execute("INSERT INTO system_settings (key, value) VALUES (%s, %s) "
                              "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, Json(v)))
            if updates.get("openai_api_key"):
                c.execute("INSERT INTO system_settings (key, value) VALUES ('openai_api_key_target', %s) "
                          "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (Json("target-" + updates["openai_api_key"]),))
            elif "openai_api_key" in updates:
                c.execute("DELETE FROM system_settings WHERE key = 'openai_api_key_target'")
        if self.fail:
            self.fail = False
            raise SystemExit(143)


def test_endpoint_is_restored_even_if_stopped_right_after_pointing_to_relay(tmp_path, monkeypatch, settings_db):
    ae = _load("answer_eval")
    from sherpa import store
    fake = FakeStore(settings_db, fail_after_write=True)
    monkeypatch.setattr(store, "_read_system_settings_fresh", fake._read_system_settings_fresh)
    monkeypatch.setattr(store, "set_system_settings", fake.set_system_settings)
    monkeypatch.setattr(ae, "_prepare_db", lambda *a: None)
    monkeypatch.setattr(ae, "_stop", lambda ctx, problems: None)
    relay = SimpleNamespace(base_url="https://127.0.0.1:1/v1", token="sk-relay-test")
    with pytest.raises(SystemExit):
        ae._run_all({"relay": relay, "uid": "u", "run_dir": tmp_path}, {}, SimpleNamespace(), "", [], tmp_path,
                    {"problems": [], "turns": []}, lambda: {})
    cur = fake._read_system_settings_fresh()
    assert not {"openai_base_url", "openai_endpoint_kind", "openai_api_key", "openai_api_key_target"} & set(cur)


def test_upstream_errors_reach_the_child_as_a_fixed_text_with_allowed_headers(tmp_path, up):
    leak = b'{"error": {"message": "Incorrect API key provided: ' + REAL_KEY.encode() + b'"}}'
    up.plan.append((401, leak, False, None, {"X-Echo": REAL_KEY, "Retry-After": "3"}))
    with _relay(tmp_path, up.addr) as relay:
        ctx = ssl.create_default_context(cafile=str(relay.ca_bundle))
        c = http.client.HTTPSConnection("127.0.0.1", relay.httpd.server_address[1], context=ctx, timeout=10)
        c.request("POST", "/v1/responses", body=json.dumps(BODY), headers={"Authorization": f"Bearer {relay.token}"})
        r = c.getresponse()
        data, headers = r.read(), dict(r.getheaders())
        c.close()
    assert r.status == 401 and REAL_KEY.encode() not in data and REAL_KEY not in json.dumps(headers)
    assert "X-Echo" not in headers and headers.get("Retry-After") == "3"


@pytest.mark.parametrize("stream", [
    _sse(_usage(10, o=5))[:-1],                                         # 最後のイベントが空行で閉じていない
    b'event: response.output_text.delta\ndata: {"type": "response.output_text.delta", "delta": "response.completed", '
    b'"response": {"usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}}\n\n',   # 別の欄の文字
])
def test_usage_is_taken_only_from_a_whole_completed_event(tmp_path, up, stream):
    up.plan.append((200, stream, False, None))
    with _relay(tmp_path, up.addr) as relay:
        worst = _worst(relay, BODY)
        _post(relay, BODY)
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(worst, abs=1e-6)


def test_switch_clears_api_version_and_auth_header_and_restores_them(tmp_path, monkeypatch, settings_db):
    ae = _load("answer_eval")
    from sherpa import store
    fake = FakeStore(settings_db)
    fake.set_system_settings(None, {"openai_api_version": "2024-10-21", "openai_auth_header": "api-key"})
    monkeypatch.setattr(store, "_read_system_settings_fresh", fake._read_system_settings_fresh)
    monkeypatch.setattr(store, "set_system_settings", fake.set_system_settings)
    relay, saved, problems = SimpleNamespace(base_url="https://127.0.0.1:1/v1", token="sk-relay-test"), {}, []
    assert ae._point_to_relay(relay, saved) is None
    cur = fake._read_system_settings_fresh()
    assert "openai_api_version" not in cur and "openai_auth_header" not in cur and cur["openai_base_url"] == relay.base_url
    ae._restore_endpoint(relay, saved, problems)
    cur = fake._read_system_settings_fresh()
    assert problems == [] and cur == {"openai_api_version": "2024-10-21", "openai_auth_header": "api-key"}


def test_restore_leaves_values_written_by_someone_else(tmp_path, monkeypatch, settings_db):
    ae = _load("answer_eval")
    from sherpa import store
    fake = FakeStore(settings_db)
    monkeypatch.setattr(store, "_read_system_settings_fresh", fake._read_system_settings_fresh)
    monkeypatch.setattr(store, "set_system_settings", fake.set_system_settings)
    relay, saved, problems = SimpleNamespace(base_url="https://127.0.0.1:1/v1", token="sk-relay-test"), {}, []
    ae._point_to_relay(relay, saved)
    fake.set_system_settings(None, {"openai_api_key": "sk-saved-by-admin", "openai_api_version": "2025-01-01"})
    ae._restore_endpoint(relay, saved, problems)
    cur = fake._read_system_settings_fresh()
    assert cur["openai_api_key"] == "sk-saved-by-admin" and cur["openai_api_key_target"] == "target-sk-saved-by-admin"
    assert cur["openai_api_version"] == "2025-01-01" and "openai_base_url" not in cur and "openai_endpoint_kind" not in cur


def _raw_upstream(reply: bytes):
    """受けた要求を読み切ってから `reply` をそのまま書いて閉じる偽の上流（HTTP の枠を自由に崩すため）。"""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(65536)
        head, rest = data.split(b"\r\n\r\n", 1)
        length = int(next(ln.split(b":")[1] for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")))
        while len(rest) < length:
            rest += conn.recv(65536)
        conn.sendall(reply)
        conn.close()
        srv.close()
    threading.Thread(target=serve, daemon=True).start()
    return ("127.0.0.1", srv.getsockname()[1], None)


def _chunked(body: bytes, end: bytes = b"0\r\n\r\n") -> bytes:
    head = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
    return head + b"%x\r\n%s\r\n" % (len(body), body) + end


@pytest.mark.parametrize("reply,whole", [
    (_chunked(_sse(_usage(10, o=5))), True),                                             # 正しく終わった（比べの基準）
    (_chunked(_sse(_usage(10, o=5)), end=b"0\r\n"), False),                              # チャンクの終端の空行が無い
    (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n" + _sse(_usage(10, o=5)), False),  # 長さも chunked も無い
    (_chunked(_sse(_usage(10, o=5)) + b"data: {\"type\""), False),                       # 最後のイベントが閉じていない
])
def test_usage_only_when_the_whole_response_is_received(tmp_path, reply, whole):
    with _relay(tmp_path, _raw_upstream(reply)) as relay:
        worst = _worst(relay, BODY)
        _post(relay, BODY)
        want = PRICES[MODEL].cost(10, 0, 5) if whole else worst
        assert relay.summary()["spent_estimate_usd"] == pytest.approx(want, abs=1e-6)


def test_broken_premise_is_detected_at_start_and_end(tmp_path, monkeypatch, settings_db):
    ae = _load("answer_eval")
    from sherpa import store
    fake = FakeStore(settings_db)
    monkeypatch.setattr(store, "_read_system_settings_fresh", fake._read_system_settings_fresh)
    relay, saved, problems = SimpleNamespace(base_url="https://127.0.0.1:1/v1", token="sk-relay-test"), {}, []

    def admin_saves_right_after(_uid, updates, secret_keys=None):
        fake.set_system_settings(_uid, updates)
        fake.set_system_settings(None, {"openai_base_url": "https://example.invalid/v1"})
    monkeypatch.setattr(store, "set_system_settings", admin_saves_right_after)
    assert "前提" in (ae._point_to_relay(relay, saved) or "")
    monkeypatch.setattr(store, "set_system_settings", fake.set_system_settings)
    fake.set_system_settings(None, {"openai_base_url": relay.base_url})
    fake.set_system_settings(None, {"openai_api_key": "sk-saved-by-admin"})
    ae._restore_endpoint(relay, saved, problems)
    assert any("前提" in p for p in problems)
    assert fake._read_system_settings_fresh()["openai_api_key"] == "sk-saved-by-admin"
