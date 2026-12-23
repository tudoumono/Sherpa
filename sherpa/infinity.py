"""Infinity（埋め込み・再ランキングのサーバー）との通信と応答の検証。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「1. 接続先と通信」

- 宛先は呼び出し元が渡す登録済みの接続先（scheme・host・port の一致）だけ。loopback も登録が要る。Ollama の許可一覧や DB の設定は読まない。
- 鍵は `Endpoint` が持つものだけを使う。中央のクラウド鍵へは倒さない。
- 送る前に止めたときは `llm_hosts.PreflightRejected`（宛先・鍵）か `ValueError`（入力）、送った後の失敗は `InfinityError`。
"""
from __future__ import annotations

import http.client
import json
import math
import urllib.error
import urllib.request
from array import array
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlparse

from . import embed_request, embed_vectors, llm, llm_hosts

_TIMEOUT = 60
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024

FailureKind = Literal["http", "redirect", "timeout", "transport", "too_large", "format", "model",
                      "count", "index", "dimension", "value"]


class InfinityError(RuntimeError):
    """送信後の失敗。`kind` で原因を区別する。応答の本文・鍵・送った文は持たない。
    http＝エラー応答／redirect＝転送の応答（追わない）／timeout・transport＝通信／too_large・format＝応答を読めない／
    model＝応答したモデルが指定と違う・確認できない／count＝件数／index＝番号の重複・範囲外／dimension＝次元／value＝有限でない値・全部 0 など
    """

    def __init__(self, kind: FailureKind, message: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


@dataclass(frozen=True)
class Endpoint:
    """1 つの接続先（`http(s)://host:port`）と、その接続先だけに送る鍵。"""
    base_url: str
    api_key: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class RankedDocument:
    """`index` は渡した候補の位置（0 始まり）。"""
    index: int
    score: float


def list_models(endpoint: Endpoint, *, allowed_urls: Collection[str], timeout: float = _TIMEOUT) -> tuple[str, ...]:
    """公開中のモデル名（受信順）。1 件も無ければ空。推論できることの確認にはならない。"""
    names: list[str] = []
    for item in _items(_call(endpoint, "/models", None, allowed_urls, timeout), "data"):
        name = item.get("id")
        if not isinstance(name, str) or not name.strip():
            raise InfinityError("format", "モデル一覧に名前の無いモデルがあります")
        if name in names:
            raise InfinityError("format", "モデル一覧に同じ名前のモデルが重複しています")
        names.append(name)
    return tuple(names)


def embed(endpoint: Endpoint, model: str, texts: list[str], *, allowed_urls: Collection[str],
          dimension: int | None = None, timeout: float = _TIMEOUT) -> list[array]:
    """`texts` と同じ順の float32 ベクトル。`dimension` を省くと先頭の長さを基準に全件の一致を確かめる（次元の実測用）。"""
    _require_texts(model, texts)
    if dimension is not None and (isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0):
        raise ValueError("次元は 1 以上の整数で指定してください")
    items = _items(_call(endpoint, "/embeddings", {"model": model, "input": texts}, allowed_urls, timeout), "data")
    ordered = _by_index(items, len(texts))
    vectors = []
    for item in ordered:
        raw = item.get("embedding")
        if not isinstance(raw, list):
            raise InfinityError("format", "埋め込みの応答にベクトルがありません")
        dimension = len(raw) if dimension is None else dimension
        if not raw or len(raw) != dimension:
            raise InfinityError("dimension", f"埋め込みの次元が一致しません（期待 {dimension}・応答 {len(raw)}）")
        # float32 に縮めた後にも確かめる（縮めると無限大や全部 0 になる値がある）
        vector = embed_vectors.to_vector(raw) if embed_vectors.is_valid_vector(raw, dimension) else None
        if vector is None or not embed_vectors.is_valid_vector(vector, dimension):
            raise InfinityError("value", "埋め込みに使えない値が含まれています")
        vectors.append(vector)
    return vectors


def rerank(endpoint: Endpoint, model: str, query: str, documents: list[str], *, allowed_urls: Collection[str],
           timeout: float = _TIMEOUT) -> list[RankedDocument]:
    """全候補の点数を高い順に返す（同点は渡した順）。候補が 1 件でも欠けた応答は使わない。"""
    _require_texts(model, documents)
    if not isinstance(query, str) or not query.strip():
        raise ValueError("質問が空です")
    body = {"model": model, "query": query, "documents": documents, "return_documents": False}
    ranked = []
    for index, item in enumerate(_by_index(_items(_call(endpoint, "/rerank", body, allowed_urls, timeout), "results"),
                                           len(documents))):
        ranked.append(RankedDocument(index, _score(item.get("relevance_score"))))
    return sorted(ranked, key=lambda r: (-r.score, r.index))


def _require_texts(model: str, texts: list[str]) -> None:
    if not isinstance(model, str) or not model.strip():
        raise ValueError("モデル名が空です")
    if not isinstance(texts, list) or not texts or not all(isinstance(text, str) for text in texts):
        raise ValueError("送る文は 1 件以上の文字列の list で指定してください")


def _origin(url: str) -> tuple[str, str, int] | None:
    """`(scheme, host, port)`。接続先として解釈できない URL は None。"""
    host_port = llm_hosts._canonical_host_port(url)
    return None if host_port is None else (urlparse(url).scheme, *host_port)


def _target(endpoint: Endpoint, path: str, allowed_urls: Collection[str]) -> str:
    """宛先を確かめ、確かめた値から送信先を組み立てる（検査した宛先と送る宛先をずらさない）。
    既存のホスト検証は scheme を見ず loopback を常に通すので、登録済みの scheme・host・port との一致も求める。
    """
    registered = {origin for origin in map(_origin, allowed_urls) if origin is not None}
    llm_hosts.assert_ollama_url_allowed(endpoint.base_url, extra_allowed={(host, port) for _, host, port in registered},
                                        system_settings={})
    origin = _origin(endpoint.base_url)
    if origin not in registered:
        raise llm_hosts.SsrfBlocked("登録済みの接続先と通信方式・ホスト・ポートが一致しません")
    scheme, host, port = origin
    return f"{scheme}://{llm_hosts.format_host_port(host, port)}{path}"


def is_valid_key(key: object) -> bool:
    return isinstance(key, str) and bool(key) and all("!" <= c <= "~" for c in key)


def _headers(endpoint: Endpoint, url: str) -> dict[str, str]:
    key = endpoint.api_key
    if key is None:
        return dict(llm_hosts.JSON_HEADERS)
    # urllib の例外は不正なヘッダの値をそのまま文言に含めるので、渡す前に確かめる
    if not is_valid_key(key):
        raise llm_hosts.PreflightRejected("接続先の鍵の形式が不正です")
    if not url.startswith("https://"):
        raise llm_hosts.PreflightRejected("鍵を使う接続先は https:// で登録してください（平文の HTTP には鍵を送りません）")
    return {**llm_hosts.JSON_HEADERS, "Authorization": f"Bearer {key}"}


def _call(endpoint: Endpoint, path: str, body: dict | None, allowed_urls: Collection[str], timeout: float) -> object:
    url = _target(endpoint, path, allowed_urls)
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode("utf-8"),
                                     headers=_headers(endpoint, url))
    try:
        with llm.no_proxy_requests(), llm.urlopen_no_redirect(request, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        exc.close()
        if 300 <= exc.code < 400:
            raise InfinityError("redirect", "接続先が別の宛先への転送を返したため中止しました", exc.code) from None
        raise InfinityError("http", f"接続先がエラーを返しました（HTTP {exc.code}）", exc.code) from None
    except (OSError, http.client.HTTPException, UnicodeError) as exc:
        if embed_request.is_timeout(exc):
            raise InfinityError("timeout", "接続先の応答が時間内に返りませんでした") from None
        raise InfinityError("transport", f"接続先と通信できませんでした（{type(exc).__name__}）") from None
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise InfinityError("too_large", "接続先の応答が大きすぎます")
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise InfinityError("format", "接続先の応答を JSON として読めません") from None
    if body is not None:
        _require_model(payload, body["model"])
    return payload


def _require_model(payload: object, model: str) -> None:
    """推論したモデルが指定どおりか確かめる。Infinity は未公開のモデル名でも別のモデルで推論して 200 を返すことがある。"""
    if not isinstance(payload, dict):
        raise InfinityError("format", "接続先の応答の形が不正です")
    if "model" not in payload:
        raise InfinityError("model", "応答したモデルを確認できません（応答にモデル名がありません）")
    if payload["model"] != model:
        raise InfinityError("model", "指定と異なるモデルが応答しました")


def _items(payload: object, name: str) -> list[dict]:
    items = payload.get(name) if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise InfinityError("format", f"接続先の応答の形が不正です（{name}）")
    return items


def _by_index(items: list[dict], expected: int) -> list[dict]:
    """応答の `index` で送った順に戻す。件数の違い・番号の重複・範囲外は受け取らない。"""
    if len(items) != expected:
        raise InfinityError("count", f"応答の件数が一致しません（期待 {expected}・応答 {len(items)}）")
    found: dict[int, dict] = {}
    for item in items:
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < expected or index in found:
            raise InfinityError("index", "応答の番号が不正か重複しています")
        found[index] = item
    return [found[index] for index in range(expected)]


def _score(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InfinityError("value", "再ランキングの点数が数値ではありません")
    try:
        score = float(value)
    except OverflowError:
        score = math.inf
    if not math.isfinite(score):
        raise InfinityError("value", "再ランキングの点数が有限の値ではありません")
    return score
