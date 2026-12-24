"""埋め込み（ベクトル）生成（内部 Elasticsearch の kNN 用）。OpenAI（Azure OpenAI を含む）／Ollama に REST（urllib）で送る。
未設定なら None＝ベクトル無効（ES は BM25 のみで動く）。cosine 前提で正規化は ES 側に任せる。
設計: docs/design/rag.md「埋め込み」
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import time

from . import embed_request, embed_vectors
from .module_entrance import install as _install_entrance

_install_entrance(__name__, "sherpa", {
    "os": "embed_config",
    "base64": "embed_vectors",
    "binascii": "embed_vectors",
    "math": "embed_vectors",
    "sys": "embed_vectors",
    "array": "embed_vectors",
    "dataclasses": "embed_request",
    "json": "embed_request",
    "logging": "embed_request",
    "re": "embed_request",
    "urllib": "embed_request",
    "socket": "embed_request",
    "threading": "embed_request",
    "embed_shrink": "embed_request",
    "llm": "embed_request",
    "_BATCH": "embed_vectors",
    "_ITEM_MAX_UTF8_BYTES": "embed_vectors",
    "_BATCH_MAX_UTF8_BYTES": "embed_vectors",
    "EMBEDDING_INPUT_ALGORITHM_ID": "embed_vectors",
    "to_vector": "embed_vectors",
    "vector_to_bytes": "embed_vectors",
    "vector_from_bytes": "embed_vectors",
    "vector_to_json": "embed_vectors",
    "ES_VECTOR_QUANT": "embed_vectors",
    "vector_to_es_bytes": "embed_vectors",
    "quantize_vector": "embed_vectors",
    "quantized_from_bytes": "embed_vectors",
    "_utf8_windows": "embed_vectors",
    "_window_batches": "embed_vectors",
    "is_valid_vector": "embed_vectors",
    "_mean_l2": "embed_vectors",
    "_decode_embedding": "embed_vectors",
    "_parse_openai_embeddings": "embed_vectors",
    "_TIMEOUT": "embed_request",
    "_SAFE_REMOTE_ERROR_FIELD": "embed_request",
    "_RETRY_STATUSES": "embed_request",
    "_RETRY_MAX_RETRIES": "embed_request",
    "_RETRY_BACKOFF_SCHEDULE": "embed_request",
    "_RETRY_MAX_TOTAL_SECONDS": "embed_request",
    "_RETRY_AFTER_MAX_SECONDS": "embed_request",
    "_float_only_urls": "embed_request",
    "_ollama_legacy_urls": "embed_request",
    "_switch_lock": "embed_request",
    "_log": "embed_request",
    "request_timeout": "embed_request",
    "_safe_failure_fields": "embed_request",
    "EmbedFailure": "embed_request",
    "_failure_sink": "embed_request",
    "_timeout_sink": "embed_request",
    "_note_failure": "embed_request",
    "_log_embed_failure": "embed_request",
    "_sleep": "embed_request",
    "is_timeout": "embed_request",
    "_retryable_http_status": "embed_request",
    "_retryable_transport_error": "embed_request",
    "_is_retryable": "embed_request",
    "_retry_after_seconds": "embed_request",
    "_note_switch": "embed_request",
    "_post_embeddings": "embed_request",
    "_embed_batch_once": "embed_request",
    "_embed_batch": "embed_request",
    "_send_batch": "embed_request",
    "reach_with_failure": "embed_request",
    "EMBED_TIMEOUT_DEFAULT": "embed_config",
    "EMBED_TIMEOUT_MIN": "embed_config",
    "EMBED_TIMEOUT_MAX": "embed_config",
    "EMBED_BATCH_DEFAULT": "embed_config",
    "EMBED_BATCH_MIN": "embed_config",
    "EMBED_BATCH_MAX": "embed_config",
    "EMBED_PARALLEL_DEFAULT": "embed_config",
    "EMBED_PARALLEL_MIN": "embed_config",
    "EMBED_PARALLEL_MAX": "embed_config",
    "EMBED_DIM_MIN": "embed_config",
    "EMBED_DIM_MAX": "embed_config",
    "_OPENAI_MODEL_DIMS": "embed_config",
    "_MODELS": "embed_config",
    "EMBED_PROVIDERS": "embed_config",
    "EMBED_PROVIDER_DEFAULT": "embed_config",
    "_OLLAMA_DIM_FAIL_TTL": "embed_config",
    "_ollama_dim_cache": "embed_config",
    "_ollama_dim_failed": "embed_config",
    "effective_embed_parallel": "embed_config",
    "_effective_int": "embed_config",
    "effective_embed_request_timeout": "embed_config",
    "effective_embed_batch_size": "embed_config",
    "openai_model_max_dim": "embed_config",
    "openai_model_default_dim": "embed_config",
    "effective_embed_dim": "embed_config",
    "InvalidEmbedProviderConfigError": "embed_config",
    "invalid_embed_provider": "embed_config",
    "effective_embed_provider": "embed_config",
    "remember_ollama_dim": "embed_config",
    "ollama_embed_dim": "embed_config",
    "_ollama_model": "embed_config",
    "_tuning": "embed_config",
    "cfg": "embed_config",
    "cloud_selected_but_unavailable": "embed_config",
    "describe": "embed_config",
    "log_target": "embed_config",
})
del _install_entrance


def _embed_batch_worker(batch: list, c: dict, deadline: float | None = None) -> tuple[list | None, dict | None, int, float]:
    """スレッドプールのワーカー本体。計測をスレッド内で閉じ、API 待ちの累積時間も主スレッドへ返す。"""
    from . import metering
    metering.acc_begin()
    started = time.monotonic()
    try:
        vecs = embed_request._send_batch(batch, c, deadline)
    except embed_request.SendCancelled:
        vecs = None  # 送信済みの計量を合算してから親で中止を確かめる
    elapsed_ms = (time.monotonic() - started) * 1000
    tokens, calls = metering.acc_end()
    return vecs, tokens, calls, elapsed_ms


def send_ahead(texts: list, c: dict, pool: concurrent.futures.Executor) -> list | None:
    """`embed` と同じ分け方で `pool` に送信だけを始める。返した future は、同じ `texts`・`c` の `embed(futures=...)` で受け取る。分けられない文なら None。"""
    try:
        batches = list(embed_vectors._window_batches(texts, c.get("batch", embed_vectors._BATCH)))
    except (TypeError, UnicodeError, ValueError):
        return None
    return [pool.submit(contextvars.copy_context().run, _embed_batch_worker, batch, c) for _origins, batch in batches]


def _embed_batches_parallel(batches: list[tuple[list, list]], c: dict, parallel: int, metrics: dict | None = None,
                            deadline: float | None = None, futures: list | None = None) -> list[list] | None:
    """有界スレッドプールで複数バッチを並列送信する（`origins` による順序復元は呼び出し元）。
    一部でも失敗したら None。早期打ち切り時も、走り始めたバッチは完了を待つ（未着手だけ cancel）。
    ワーカーは `contextvars.copy_context().run()` で起動する（`llm.no_proxy_requests()` を伝播させるため）。
    `futures`（`send_ahead`）を渡すと、新しく送らずにその結果を受け取る（取り消し済みを含めば失敗）。
    """
    from . import metering
    results: list[list | None] = [None] * len(batches)
    failed = futures is not None and any(future.cancelled() for future in futures)
    merged: set = set()
    future_to_index: dict = {}

    def _merge(future) -> tuple:
        """完了した future の計測を 1 回だけ主スレッドへ合算し、戻り値を返す。"""
        vecs, tokens, calls, elapsed_ms = future.result()
        if future not in merged:
            merged.add(future)
            if metrics is not None:
                metrics["api_cumulative_ms"] = metrics.get("api_cumulative_ms", 0.0) + elapsed_ms
            if calls:
                metering.acc_merge(tokens, calls)
        return vecs, tokens, calls

    executor = None
    try:
        if futures is not None:
            future_to_index.update((future, index) for index, future in enumerate(futures))
        else:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=min(parallel, len(batches)))
            for index, (_origins, batch) in enumerate(batches):
                ctx = contextvars.copy_context()
                future = executor.submit(ctx.run, _embed_batch_worker, batch, c, *(() if deadline is None else (deadline,)))
                future_to_index[future] = index
        for future in () if failed else concurrent.futures.as_completed(future_to_index):
            index = future_to_index[future]
            try:
                vecs, _tokens, _calls = _merge(future)
            except concurrent.futures.CancelledError:
                failed = True  # 結果の無いバッチ＝失敗
                break
            batch = batches[index][1]
            if not isinstance(vecs, list) or len(vecs) != len(batch):
                failed = True
                # 以降の完了は待たない（`finally` の `shutdown` が未着手を cancel する。`shutdown()` は 1 回だけ呼ぶ）
                break
            results[index] = vecs
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        else:   # プールはほかのまとまりも使うので閉じない
            concurrent.futures.wait([future for future in future_to_index if not future.cancel()])
        # 早期打ち切り後に完了した実行中バッチの計測も記録に載せる
        for future in future_to_index:
            if future.done() and not future.cancelled():
                try:
                    _merge(future)
                except Exception:
                    pass
    return None if failed else results


def _note_bad_vector(vector, dimension: int) -> None:
    got = len(vector) if isinstance(vector, (list, tuple)) else None
    embed_request._note_failure(embed_request.EmbedFailure("dimension" if got is not None and got != dimension else "invalid", got_dim=got))


def embed_with_failure(texts: list, c: dict, *, user_id: str | None = None, world: str | None = None,
                       deadline_s: float | None = None) -> tuple[list | None, embed_request.EmbedFailure | None]:
    """`embed` と同じ送信を 1 回行い、`(ベクトル群, 失敗理由)` を返す（接続診断用）。成功時の失敗理由は None。"""
    sink: list = []
    token = embed_request._failure_sink.set(sink)
    try:
        vecs = embed(texts, c, user_id=user_id, world=world, deadline_s=deadline_s)
    finally:
        embed_request._failure_sink.reset(token)
    return vecs, (sink[0] if sink and vecs is None else None)


def embed(texts: list, c: dict, *, user_id: str | None = None, world: str | None = None,
          metrics: dict | None = None, deadline_s: float | None = None, futures: list | None = None) -> list | None:
    """テキスト群 → ベクトル群（順序対応）。一部でも失敗したら None（ベクトル無効＝BM25 へ）。
    バッチループ全体を `metering.acc_begin()`／`acc_end()` で囲み、`kind='embed'` で 1 呼び出し 1 行記録する。
    `deadline_s`（省略可）: 呼び出し全体の総期限（秒）。通信の応答待ちと再送をこの残り時間で打ち切り、間に合わなければ None。取り込みは渡さない。
    `futures`（省略可）: 同じ `texts`・`c` で `send_ahead` が始めた送信。新しく送らずに受け取り、検証と計量は同じように行う。
    """
    if not isinstance(c, dict) or not texts or not isinstance(texts, list) or any(not isinstance(text, str) for text in texts):
        return None
    dimension = c.get("dim")
    provider = c.get("provider")
    if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension <= 0 or not isinstance(provider, str):
        return None
    from . import metering
    deadline = None if deadline_s is None else time.monotonic() + deadline_s
    metering.acc_begin()
    completed = False
    api_measure: dict = {"api_cumulative_ms": 0.0}
    try:
        grouped: list[list[list]] = [[] for _text in texts]
        try:
            batches = list(embed_vectors._window_batches(texts, c.get("batch", embed_vectors._BATCH)))
        except (TypeError, UnicodeError, ValueError):
            return None
        parallel = c.get("parallel")
        if not isinstance(parallel, int) or isinstance(parallel, bool) or parallel < 1:
            parallel = 1
        if futures is not None or (len(batches) >= 2 and parallel > 1):
            results = _embed_batches_parallel(batches, c, parallel, metrics=api_measure, deadline=deadline, futures=futures)
            embed_request.check_send()
            if results is None:
                return None
            for (origins, _batch), vecs in zip(batches, results):
                for origin, vector in zip(origins, vecs):
                    if not embed_vectors.is_valid_vector(vector, dimension):
                        _note_bad_vector(vector, dimension)
                        return None
                    grouped[origin].append(vector)
        else:
            for origins, batch in batches:
                started = time.monotonic()
                vecs = embed_request._send_batch(batch, c, deadline)
                api_measure["api_cumulative_ms"] += (time.monotonic() - started) * 1000
                embed_request.check_send()
                if not isinstance(vecs, list) or len(vecs) != len(batch):
                    embed_request._note_failure(embed_request.EmbedFailure("invalid"))
                    return None
                for origin, vector in zip(origins, vecs):
                    if not embed_vectors.is_valid_vector(vector, dimension):
                        _note_bad_vector(vector, dimension)
                        return None
                    grouped[origin].append(vector)
        out: list = []
        for vectors in grouped:
            if not vectors:
                return None
            if len(vectors) == 1:  # 短文は v1 と byte-identical な vector を維持
                out.append(vectors[0])
                continue
            pooled = embed_vectors._mean_l2(vectors, dimension)
            if pooled is None:
                return None
            out.append(pooled)
        completed = True
        return out
    finally:
        tokens, n = metering.acc_end()
        if metrics is not None:
            metrics["api_calls"] = metrics.get("api_calls", 0) + n
            metrics["api_cumulative_ms"] = metrics.get("api_cumulative_ms", 0.0) + api_measure["api_cumulative_ms"]
            if n:
                if isinstance(tokens, dict) and isinstance(tokens.get("input_tokens"), int):
                    metrics["input_tokens"] = metrics.get("input_tokens", 0) + tokens["input_tokens"]
                else:
                    metrics["input_tokens_unavailable"] = True
        if n:
            from uuid import uuid4

            from .ingest import background
            run_id = background.active_run_id()
            extra = {}
            if run_id is not None:
                extra["meta"] = {"ingest_run_id": run_id, "embedding_id": uuid4().hex,
                                 "completed": completed, "input_count": len(texts),
                                 "attempts": n, "planned_batches": len(batches)}
            metering.record("embed", c["provider"], c["model"], tokens,
                            user_id=user_id, world=world, calls=n, **extra)
