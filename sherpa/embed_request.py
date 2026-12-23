"""埋め込みの送信・再試行・失敗の分類。"""
from __future__ import annotations

import contextvars
import dataclasses
import json
import logging
import re
import socket
import threading
import time
import urllib.error
from array import array
from collections.abc import Callable

from . import embed_shrink, embed_vectors, llm


_TIMEOUT = 60
_SAFE_REMOTE_ERROR_FIELD = re.compile(r"[A-Za-z0-9_.-]{1,80}")
# 429/5xx と一時的な通信エラーだけ再送する（429 以外の 4xx は再送しない）
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_MAX_RETRIES = 5  # 最初の送信を含めない再送回数
_RETRY_BACKOFF_SCHEDULE = (1, 2, 4, 8, 16)
_RETRY_MAX_TOTAL_SECONDS = 300
_RETRY_AFTER_MAX_SECONDS = 60
# 埋め込み API には `encoding_format: "base64"` を付けて送り、float32 リトルエンディアンのバイト列を `array('f')` に戻す。
# 次の 2 つはプロセスの間だけ持つ切り替えの記録（再起動で戻る）
_float_only_urls: set = set()  # base64 の指定に 400 を返し、指定なしでは通った接続先（送信先 URL）
_ollama_legacy_urls: set = set()  # `/v1/embeddings` が 404 で、`/api/embed` なら通った Ollama（ベース URL）
_switch_lock = threading.Lock()
# 専用ログ（sherpa.embed）
_log = logging.getLogger("sherpa.embed")


class SendCancelled(Exception):
    """呼び出し元が後続の埋め込み送信を中止した。"""


_send_check: contextvars.ContextVar[Callable[[], None] | None] = contextvars.ContextVar("embed_send_check", default=None)


def check_send() -> None:
    check = _send_check.get()
    if check is not None:
        check()


def request_timeout(c: dict | None) -> int:
    """接続設定 `c` の 1 回の待ち時間。設定が既定のままなら `c` は何も持たず `_TIMEOUT`。"""
    return (c or {}).get("timeout_s", _TIMEOUT)


def _safe_failure_fields(exc: Exception) -> tuple[int | None, str, str | None]:
    """API 失敗から本文・key・header・message を除いた分類だけを返す。"""
    status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
    error_type = type(exc).__name__
    error_code = None
    if isinstance(exc, urllib.error.HTTPError):
        try:
            payload = json.loads(exc.read())
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict):
                selected_type = error.get("type")
                selected_code = error.get("code")
                if isinstance(selected_type, str) and _SAFE_REMOTE_ERROR_FIELD.fullmatch(selected_type):
                    error_type = selected_type
                if isinstance(selected_code, str) and _SAFE_REMOTE_ERROR_FIELD.fullmatch(selected_code):
                    error_code = selected_code
        except (OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
            pass
    return status, error_type, error_code


@dataclasses.dataclass(frozen=True)
class EmbedFailure:
    """埋め込みが失敗した理由（接続診断用）。状態コード・例外の型名・期限切れ・応答の検証だけを持ち、鍵や本文は入れない。
    kind: "http"｜"error"（通信などの例外）｜"timeout"（1 回の要求の待ち時間切れ）｜"deadline"｜"dimension"（次元不一致）｜"invalid"（応答の形が不正）
    """
    kind: str
    status: int | None = None
    error_type: str | None = None
    got_dim: int | None = None
    deployment_not_found: bool = False


# `embed_with_failure` が立てる失敗の受け皿（最初の 1 件だけ残す）。並列ワーカーへはコンテキストごと渡る
_failure_sink: contextvars.ContextVar[list | None] = contextvars.ContextVar("embed_failure_sink", default=None)


# 件数を減らして送り直せる送信が立てる、待ち時間切れの受け皿（立っていなければ待ち時間切れも今までどおり再送する）
_timeout_sink: contextvars.ContextVar[list | None] = contextvars.ContextVar("embed_timeout_sink", default=None)
# 分割した後の 1 回ごとの送信を包む `(部分, 送信) -> ベクトル群か None`（無ければそのまま送る）。並列ワーカーへはコンテキストごと渡る
_send_wrap: contextvars.ContextVar[Callable | None] = contextvars.ContextVar("embed_send_wrap", default=None)


def _note_failure(failure: EmbedFailure) -> None:
    sink = _failure_sink.get()
    if sink is not None and not sink:
        sink.append(failure)


def _log_embed_failure(c: dict, exc: Exception) -> None:
    """最後の失敗をログに残し、受け皿があれば同じ分類を渡す。守ること: `_safe_failure_fields` は応答の本文を読み切るので 1 回だけ呼ぶ。"""
    status, error_type, error_code = _safe_failure_fields(exc)
    _note_failure(EmbedFailure("http" if status is not None else ("timeout" if is_timeout(exc) else "error"),
                               status=status, error_type=error_type,
                               deployment_not_found=status == 404 and error_code == "DeploymentNotFound"))
    _log.warning(
        "embedding request failed: provider=%s status=%s error_type=%s error_code=%s",
        c.get("provider"), status, error_type, error_code,
    )


def _sleep(seconds: float) -> None:
    """`time.sleep` のモジュール関数越し呼び出し（テストが差し替えられるように）。"""
    time.sleep(seconds)


def is_timeout(exc: BaseException) -> bool:
    """1 回の要求の待ち時間切れか（例外の型で決める）。`URLError` に包まれた待ち時間切れも含む。"""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else None
    return isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout))


def _retryable_http_status(exc: Exception) -> bool:
    """429/5xx のみ再送対象。"""
    return isinstance(exc, urllib.error.HTTPError) and exc.code in _RETRY_STATUSES


def _retryable_transport_error(exc: Exception) -> bool:
    """一時的な通信エラー（非 HTTPError の `URLError`／timeout／接続エラー）。"""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    return isinstance(exc, (urllib.error.URLError, socket.timeout, ConnectionError))


def _is_retryable(exc: Exception) -> bool:
    return _retryable_http_status(exc) or _retryable_transport_error(exc)


def _retry_after_seconds(exc: Exception) -> int | None:
    """`Retry-After` ヘッダ（整数秒のみ・上限 `_RETRY_AFTER_MAX_SECONDS`）。無い・不正なら None（指数バックオフへ）。"""
    if not isinstance(exc, urllib.error.HTTPError) or exc.headers is None:
        return None
    raw = exc.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    return min(seconds, _RETRY_AFTER_MAX_SECONDS)


def _note_switch(targets: set, key: str, message: str, *args) -> None:
    """切り替えを記録し、そのプロセスで最初の 1 回だけログに 1 行出す。"""
    with _switch_lock:
        if key in targets:
            return
        targets.add(key)
    _log.warning(message, *args)


def _post_embeddings(post, url: str, headers: dict, body: dict, timeout: int, provider: str) -> dict:
    """`encoding_format: "base64"` を付けて送る。400 が返り、付けずに送り直すと通ったら、その送信先は以降プロセスの間付けずに送る。
    付けずに送っても失敗するときは切り替えず、その失敗をそのまま送出する。
    """
    from . import metering
    check_send()
    if url in _float_only_urls:
        return post(url, headers, body, timeout)
    try:
        return post(url, headers, {**body, "encoding_format": "base64"}, timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 400:
            raise
        exc.close()
    metering.acc_add(None)  # 400 で終わった試行も物理送信として数える
    check_send()
    r = post(url, headers, body, timeout)
    _note_switch(_float_only_urls, url,
                 "embedding endpoint rejected encoding_format=base64 (400); sending float from now on: provider=%s", provider)
    return r


def _embed_batch_once(texts: list, c: dict, timeout: int = _TIMEOUT) -> list | None:
    """1 回分の HTTP 送信（再送なし）。ネットワーク／HTTP 例外はそのまま送出する（`_embed_batch` が分類する）。応答の形が壊れていれば None。"""
    from . import metering
    if c["provider"] == "openai":
        # `cfg()` が渡した snapshot で接続先を解決する。送信は OpenAI 専用の送信前ガード付き `llm.openai_post_json`
        _sys_s = c.get("system_settings")
        r = _post_embeddings(llm.openai_post_json, llm.openai_url("embeddings", system_settings=_sys_s),
                             llm.openai_headers(c["key"], system_settings=_sys_s),
                             {"model": c["model"], "input": texts, "dimensions": c["dim"]}, timeout, "openai")
        metering.acc_add(metering.usage_from_openai_embed(r))
        # ここから先は応答の解析。壊れた応答は例外にせず None（再送ループに二重計上させない）
        return embed_vectors._parse_openai_embeddings(r, len(texts), c.get("dim"))
    if c["provider"] == "ollama":
        # Ollama の文書・質問は環境の HTTP(S)_PROXY へ渡さない
        base = c["url"]
        with llm.no_proxy_requests():
            if base not in _ollama_legacy_urls:
                try:
                    r = _post_embeddings(llm.post_json, llm.ollama_url(base, "/v1/embeddings"), llm.JSON_HEADERS,
                                         {"model": c["model"], "input": texts}, timeout, "ollama")
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
                    exc.close()
                    metering.acc_add(None)  # 404 で終わった試行も物理送信として数える
                else:
                    metering.acc_add(metering.usage_from_openai_embed(r))
                    return embed_vectors._parse_openai_embeddings(r, len(texts), c.get("dim"))
            check_send()
            r = llm.post_json(llm.ollama_url(base, "/api/embed"), llm.JSON_HEADERS,
                              {"model": c["model"], "input": texts}, timeout)
        if base not in _ollama_legacy_urls:
            _note_switch(_ollama_legacy_urls, base,
                         "ollama has no /v1/embeddings (404); using /api/embed from now on")
        metering.acc_add(metering.usage_from_ollama_embed(r))
        return r.get("embeddings") if isinstance(r, dict) else None
    if c["provider"] == "infinity":
        from . import embed_infinity
        check_send()
        return embed_infinity.send(texts, c, timeout)


def _embed_batch(texts: list, c: dict, deadline: float | None = None) -> list | None:
    """1 バッチ分の送信＋429/5xx・一時的通信エラーの再送（`Retry-After` 優先・無ければ指数バックオフ・最大 `_RETRY_MAX_RETRIES` 回・合計 `_RETRY_MAX_TOTAL_SECONDS` 秒で打ち切り None）。
    `deadline`（`time.monotonic()` の絶対時刻・省略可）を渡すと、合計の打ち切りをそれより早め、初回を含む各送信の応答待ちも残り時間で切る（検索の質問用）。省略時の動作は変えない。
    `_timeout_sink` が立っているときは、待ち時間切れを再送せずに印を足して None で返す（呼び出し側が件数を減らして送り直す）。
    """
    from . import metering
    start = time.monotonic()
    give_up_at = (start + _RETRY_MAX_TOTAL_SECONDS if deadline is None
                  else min(start + max(_RETRY_MAX_TOTAL_SECONDS, request_timeout(c)), deadline))   # 総期限つきでも最初の要求は設定の待ち時間をまるごと使える
    retries = 0
    while True:
        # 合計上限は HTTP の応答待ちも含めて守る（再送時は残り時間を timeout の上限にする）
        timeout = request_timeout(c)
        if retries or deadline is not None:
            remaining = give_up_at - time.monotonic()
            if remaining < 1:
                _note_failure(EmbedFailure("deadline"))
                return None  # 1 秒未満では送らない
            timeout = min(request_timeout(c), int(remaining))
        check_send()
        try:
            got = _embed_batch_once(texts, c, timeout)
            if deadline is not None and time.monotonic() > deadline:
                _note_failure(EmbedFailure("deadline"))
                return None  # 期限を過ぎて届いた応答は使わない（検索は全文検索で続ける）
            if got is None:
                _note_failure(EmbedFailure("invalid"))
            return got
        except SendCancelled:
            raise
        except Exception as exc:
            # 失敗した試行も物理送信として数える（トークンは不明なので `acc_add(None)`）。送信前ガードの拒否は送っていないので数えない
            if not isinstance(exc, llm.PreflightRejected):
                metering.acc_add(None)
            sink = _timeout_sink.get()
            if sink is not None and is_timeout(exc):
                sink.append(True)
                _log_embed_failure(c, exc)
                return None
            if not _is_retryable(exc) or retries >= _RETRY_MAX_RETRIES:
                _log_embed_failure(c, exc)
                return None
            wait = _retry_after_seconds(exc)
            if wait is None:
                wait = _RETRY_BACKOFF_SCHEDULE[min(retries, len(_RETRY_BACKOFF_SCHEDULE) - 1)]
            if time.monotonic() + wait > give_up_at:
                _log_embed_failure(c, exc)
                return None
            check_send()
            retries += 1
            status, error_type, _error_code = _safe_failure_fields(exc)
            _log.warning(
                "embedding request retry: provider=%s attempt=%s status=%s error_type=%s wait=%.1fs",
                c.get("provider"), retries, status, error_type, wait,
            )
            _sleep(wait)


def _send_batch(batch: list, c: dict, deadline: float | None) -> list | None:
    """1 バッチを送る。待ち時間切れなら、その回の中で件数を半分にして送り直す（`embed_shrink`）。
    守ること: Infinity の包みの無い送信（質問や比べる文と、決まった文）は分けない。別の要求では、同じモデルが答えたと言えない。
    """
    wrap = _send_wrap.get()

    def send(part):
        return _embed_batch(part, c) if deadline is None else _embed_batch(part, c, deadline)

    if wrap is None and c.get("provider") == "infinity":
        return send(batch)

    def once(part, timed_out):
        token = _timeout_sink.set(timed_out)
        try:
            return send(part) if wrap is None else wrap(part, send)
        finally:
            _timeout_sink.reset(token)
    return embed_shrink.send_halving(batch, once, embed_shrink.state_of(c, c.get("batch", embed_vectors._BATCH)))


def reach_with_failure(texts: list, c: dict, *, deadline_s: float | None = None) -> tuple[list | None, EmbedFailure | None]:
    """設定の次元を使わず、通常の送信（`_embed_batch`）と同じ経路で 1 バッチ送り、`(応答のベクトル群, 失敗理由)` を返す。
    各ベクトルは自身の長さを次元とみなして有限・非ゼロを確かめる（次元の実測と、次元が未実測の Ollama への接続診断専用・索引や検索には使わない）。
    """
    sink: list = []
    token = _failure_sink.set(sink)
    try:
        vecs = _embed_batch(texts, c, None if deadline_s is None else time.monotonic() + deadline_s)
        if vecs is not None and not (len(vecs) == len(texts) and all(isinstance(v, (list, array)) and embed_vectors.is_valid_vector(v, len(v)) for v in vecs)):
            _note_failure(EmbedFailure("invalid"))
            vecs = None
    finally:
        _failure_sink.reset(token)
    return vecs, (sink[0] if sink and vecs is None else None)
