"""Infinity との通信（`sherpa/infinity.py`）。偽の HTTP の受け口（127.0.0.1）か、HTTP を開く所だけを偽物に替えて確かめる。"""
from __future__ import annotations

import io
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from sherpa import infinity, llm, llm_hosts, store
from sherpa.infinity import Endpoint, InfinityError

KEY = "example-key-a"
REMOTE = "https://gpu.example.com:7997"
LOCAL = "http://127.0.0.1:7997"


class _Server:
    """決めた応答を返し、受けた要求（方法・パス・見出し・本文）を残す。"""

    def __init__(self):
        self.requests: list[tuple[str, str, dict, dict | None]] = []
        self.status, self.reply, self.headers = 200, {}, {}
        owner = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                names = {k.lower(): v for k, v in self.headers.items()}
                owner.requests.append((self.command, self.path, names, json.loads(body) if body else None))
                raw = owner.reply if isinstance(owner.reply, bytes) else json.dumps(owner.reply).encode()
                self.send_response(owner.status)
                for k, v in owner.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def servers():
    made = [_Server(), _Server()]
    yield made
    for s in made:
        s.close()


@pytest.fixture
def server(servers):
    return servers[0]


class _Opener:
    """HTTP を開く所の偽物。`result` が例外なら送出し、それ以外は本文として返す。"""

    def __init__(self, result):
        self.result, self.requests = result, []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.result, BaseException):
            raise self.result
        return io.BytesIO(json.dumps(self.result).encode())


@pytest.fixture
def opener(monkeypatch):
    """プロキシを使わない側だけを差し替える。プロキシを使いうる側を開いたら落とす。"""
    direct = _Opener({"data": []})
    monkeypatch.setattr(llm, "_NO_REDIRECT_NO_PROXY_OPENER", direct)
    monkeypatch.setattr(llm, "_NO_REDIRECT_OPENER", _Opener(AssertionError("プロキシを使いうる経路で送った")))
    return direct


def _vectors(*rows):
    return {"model": "m", "data": [{"index": i, "embedding": v} for i, v in rows]}


def _scores(*rows):
    return {"model": "m", "results": [{"index": i, "relevance_score": s} for i, s in rows]}


def _embed(server, texts=("架空の文A", "架空の文B"), **kw):
    return infinity.embed(Endpoint(server.url), "m", list(texts), allowed_urls=(server.url,), **kw)


def _rerank(server, documents=("候補A", "候補B")):
    return infinity.rerank(Endpoint(server.url), "m", "架空の質問", list(documents), allowed_urls=(server.url,))


# ===== 正常な応答 =====

def test_models_lists_names_and_empty_is_not_a_failure(server):
    server.reply = {"data": [{"id": "embed-a"}, {"id": "rank-a"}]}
    assert infinity.list_models(Endpoint(server.url + "/"), allowed_urls=(server.url,)) == ("embed-a", "rank-a")
    assert server.requests[0][:2] == ("GET", "/models")
    server.reply = {"data": []}
    assert infinity.list_models(Endpoint(server.url), allowed_urls=(server.url,)) == ()


def test_embed_restores_input_order(server):
    server.reply = _vectors((1, [0.0, 2.0]), (0, [1.0, 0.0]))
    assert [v.tolist() for v in _embed(server, dimension=2)] == [[1.0, 0.0], [0.0, 2.0]]
    method, path, headers, body = server.requests[0]
    assert (method, path, body) == ("POST", "/embeddings", {"model": "m", "input": ["架空の文A", "架空の文B"]})
    assert "authorization" not in headers


def test_rerank_sorts_by_score_and_keeps_input_order_on_tie(server):
    server.reply = _scores((2, 0.5), (1, 0.9), (0, 0.5))
    got = _rerank(server, ("候補A", "候補B", "候補C"))
    assert [(r.index, r.score) for r in got] == [(1, 0.9), (0, 0.5), (2, 0.5)]
    assert server.requests[0][1] == "/rerank"
    assert server.requests[0][3] == {"model": "m", "query": "架空の質問", "documents": ["候補A", "候補B", "候補C"],
                                     "return_documents": False}


# ===== 使えない応答 =====

@pytest.mark.parametrize("reply, dimension, kind", [
    (_vectors((0, [1.0, 0.0])), 2, "count"),
    (_vectors((0, [1.0, 0.0]), (0, [0.0, 1.0])), 2, "index"),
    (_vectors((0, [1.0, 0.0]), (2, [0.0, 1.0])), 2, "index"),
    (_vectors((0, [1.0, 0.0]), (True, [0.0, 1.0])), 2, "index"),
    (_vectors((0, [1.0, 0.0]), (None, [0.0, 1.0])), 2, "index"),
    (_vectors((0, [1.0, 0.0]), (1, [0.0, 1.0])), 3, "dimension"),
    (_vectors((0, [1.0, 0.0]), (1, [0.0, 1.0, 0.0])), None, "dimension"),
    (_vectors((0, []), (1, [])), None, "dimension"),
    (_vectors((0, [1.0, 0.0]), (1, [float("nan"), 1.0])), 2, "value"),
    (_vectors((0, [1.0, 0.0]), (1, [float("inf"), 1.0])), 2, "value"),
    (_vectors((0, [1.0, 0.0]), (1, [1e100, 1.0])), 2, "value"),   # float32 では無限大になる
    (_vectors((0, [1.0, 0.0]), (1, [0.0, 0.0])), 2, "value"),
    (_vectors((0, [1.0, 0.0]), (1, ["1", True])), 2, "value"),
    (_vectors((0, [1.0, 0.0]), (1, None)), 2, "format"),
    ({"model": "m", "data": None}, 2, "format"),
    ([], 2, "format"),
    (b"<html>", 2, "format"),
])
def test_embed_rejects_unusable_reply(server, reply, dimension, kind):
    server.reply = reply
    with pytest.raises(InfinityError) as exc:
        _embed(server, dimension=dimension)
    assert exc.value.kind == kind


@pytest.mark.parametrize("reply, kind", [
    (_scores((0, 0.5)), "count"),
    (_scores((0, 0.5), (0, 0.4)), "index"),
    (_scores((0, 0.5), (-1, 0.4)), "index"),
    (_scores((0, 0.5), (1, float("nan"))), "value"),
    (_scores((0, 0.5), (1, 10 ** 400)), "value"),
    (_scores((0, 0.5), (1, "0.4")), "value"),
    (_scores((0, 0.5), (1, True)), "value"),
    ({"model": "m", "data": []}, "format"),
    ([], "format"),
])
def test_rerank_rejects_unusable_reply(server, reply, kind):
    server.reply = reply
    with pytest.raises(InfinityError) as exc:
        _rerank(server)
    assert exc.value.kind == kind


@pytest.mark.parametrize("call, good", [
    (_embed, _vectors((0, [1.0, 0.0]), (1, [0.0, 1.0]))),
    (_rerank, _scores((0, 0.5), (1, 0.4))),
])
@pytest.mark.parametrize("answered", [{}, {"model": None}, {"model": ""}, {"model": "other-model"}, {"model": "M"},
                                      {"model": "m "}, {"model": ["m"]}])
def test_reply_from_unconfirmed_model_is_rejected_and_next_call_works(server, call, good, answered):
    # モデル名のほかは正しい応答にして、モデルの確認だけで止まることを確かめる
    server.reply = {**{k: v for k, v in good.items() if k != "model"}, **answered}
    with pytest.raises(InfinityError) as exc:
        call(server)
    assert exc.value.kind == "model"
    assert "other-model" not in str(exc.value)
    server.reply = good
    assert len(call(server)) == 2


@pytest.mark.parametrize("data", [[{"id": "a"},{"id": "a"}], [{"id": ""}], [{}], ["a"]])
def test_models_rejects_unusable_reply(server, data):
    server.reply = {"data": data}
    with pytest.raises(InfinityError) as exc:
        infinity.list_models(Endpoint(server.url), allowed_urls=(server.url,))
    assert exc.value.kind == "format"


def test_too_large_reply_is_rejected(server, monkeypatch):
    monkeypatch.setattr(infinity, "_MAX_RESPONSE_BYTES", 10)
    server.reply = {"data": [{"id": "embed-a"}]}
    with pytest.raises(InfinityError) as exc:
        infinity.list_models(Endpoint(server.url), allowed_urls=(server.url,))
    assert exc.value.kind == "too_large"


# ===== 通信の失敗 =====

def test_http_error_keeps_status_without_body_and_next_call_works(server):
    server.status, server.reply = 503, {"detail": "remote-secret-text"}
    with pytest.raises(InfinityError) as exc:
        _embed(server)
    assert (exc.value.kind, exc.value.status) == ("http", 503)
    assert "remote-secret-text" not in str(exc.value)
    server.status, server.reply = 200, _vectors((0, [1.0]), (1, [2.0]))
    assert len(_embed(server)) == 2


def test_redirect_is_not_followed(servers):
    first, other = servers
    first.status, first.headers = 307, {"Location": other.url + "/embeddings"}
    with pytest.raises(InfinityError) as exc:
        _embed(first)
    assert (exc.value.kind, exc.value.status) == ("redirect", 307)
    assert other.requests == []


@pytest.mark.parametrize("error, kind", [
    (TimeoutError(), "timeout"),
    (urllib.error.URLError(TimeoutError()), "timeout"),
    (urllib.error.URLError(ConnectionRefusedError()), "transport"),
    (ConnectionResetError(), "transport"),
])
def test_transport_failures_are_distinguished(opener, error, kind):
    opener.result = error
    with pytest.raises(InfinityError) as exc:
        infinity.list_models(Endpoint(LOCAL), allowed_urls=(LOCAL,))
    assert exc.value.kind == kind


# ===== 宛先と鍵 =====

@pytest.mark.parametrize("url, allowed", [
    (REMOTE, ()),
    ("https://gpu.example.com:7998", (REMOTE,)),
    ("https://other.example.com:7997", (REMOTE,)),
    ("http://gpu.example.com:7997", (REMOTE,)),
    (REMOTE, ("http://gpu.example.com:7997",)),
    (LOCAL, ()),
    (LOCAL, (REMOTE,)),
    ("http://127.0.0.1:7998", (LOCAL,)),
    ("http://localhost:7997", (LOCAL,)),
    ("https://127.0.0.1:7997", (LOCAL,)),
    (REMOTE + "/v1", (REMOTE,)),
    ("https://user:pass@gpu.example.com:7997", (REMOTE,)),
    ("file:///tmp/x", ("file:///tmp/x",)),
    ("", ()),
])
def test_unregistered_destination_is_blocked_before_sending(opener, monkeypatch, url, allowed):
    # Ollama 用の許可一覧に同じ宛先があっても、Infinity の接続先としては許可しない
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {"ollama_allowlist": ["gpu.example.com:7997"]})
    # 鍵の検査（PreflightRejected）ではなく、宛先の検査で止まることを型で確かめる
    with pytest.raises(llm_hosts.SsrfBlocked) as exc:
        infinity.embed(Endpoint(url, KEY), "m", ["架空の文"], allowed_urls=allowed)
    assert opener.requests == []
    assert KEY not in str(exc.value) and "pass" not in str(exc.value)


def test_registered_destination_matches_across_notation(opener):
    infinity.list_models(Endpoint("HTTPS://GPU.example.com/"), allowed_urls=("https://gpu.example.com:443",))
    assert opener.requests[0].full_url == "https://gpu.example.com:443/models"


def test_each_endpoint_sends_only_its_own_key(opener):
    other = "https://gpu.example.com:7998"
    allowed = (REMOTE, other)
    for endpoint in (Endpoint(REMOTE, KEY), Endpoint(other, "example-key-b"), Endpoint(other)):
        infinity.list_models(endpoint, allowed_urls=allowed)
    assert [(r.full_url, r.get_header("Authorization")) for r in opener.requests] == [
        (REMOTE + "/models", f"Bearer {KEY}"),
        (other + "/models", "Bearer example-key-b"),
        (other + "/models", None),
    ]


def test_central_cloud_key_is_never_used(opener, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "example-central-key")
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {"openai_api_key": "example-central-key"})
    infinity.list_models(Endpoint(REMOTE), allowed_urls=(REMOTE,))
    assert "example-central-key" not in str(opener.requests[0].header_items())


@pytest.mark.parametrize("url, key", [
    ("http://gpu.example.com:7997", KEY),
    ("http://127.0.0.1:7997", KEY),
    (REMOTE, ""),
    (REMOTE, "bad\r\nkey"),
    (REMOTE, {"key": "bad"}),
])
def test_key_is_not_sent_over_http_or_in_bad_form(opener, url, key):
    with pytest.raises(llm_hosts.PreflightRejected) as exc:
        infinity.list_models(Endpoint(url, key), allowed_urls=(url,))
    assert opener.requests == []
    assert KEY not in str(exc.value) and "bad" not in str(exc.value)


def test_key_is_hidden_from_repr():
    assert KEY not in repr(Endpoint(REMOTE, KEY))


# ===== 送る前の入力の確認 =====

@pytest.mark.parametrize("call", [
    lambda e: infinity.embed(e, "m", [], allowed_urls=(LOCAL,)),
    lambda e: infinity.embed(e, "m", "文字列", allowed_urls=(LOCAL,)),
    lambda e: infinity.embed(e, " ", ["a"], allowed_urls=(LOCAL,)),
    lambda e: infinity.embed(e, "m", ["a"], allowed_urls=(LOCAL,), dimension=0),
    lambda e: infinity.rerank(e, "m", " ", ["a"], allowed_urls=(LOCAL,)),
    lambda e: infinity.rerank(e, "m", "q", [], allowed_urls=(LOCAL,)),
])
def test_bad_input_is_rejected_before_sending(opener, call):
    with pytest.raises(ValueError):
        call(Endpoint(LOCAL))
    assert opener.requests == []
