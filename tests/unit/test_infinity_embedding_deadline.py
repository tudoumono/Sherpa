"""Infinity への埋め込みの待ち時間に、送信直前の設定の読み直しを含める試験。
偽物は時計・設定の保存先・HTTP を開く所だけ。
"""
from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest

from sherpa import embeddings, llm, metering, store

URL, MODEL = "http://gpu.internal:7997", "demo/embed"
CONFIG = {"provider": "infinity", "url": URL, "model": MODEL, "dim": 3, "timeout_s": 10}


@pytest.fixture
def env(monkeypatch):
    real = time.monotonic
    r = SimpleNamespace(elapsed=0.0, read_sec=0.0, limits=[], timeouts=[], usage=[])
    system = {"ollama_allowlist": ["gpu.internal:7997"],
              "ai_registry": {URL: {"name": "検索用", "kind": "infinity", "models": [{"name": MODEL, "embed": True}]}}}

    def read(**kw):
        r.limits.append(kw)
        r.elapsed += r.read_sec
        return system

    def send(request, timeout=None):
        r.timeouts.append(timeout)
        rows = [{"index": i, "embedding": [0.1, 0.2, 0.3]} for i, _ in enumerate(json.loads(request.data)["input"])]
        return io.BytesIO(json.dumps({"model": MODEL, "data": rows}).encode())

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(time, "monotonic", lambda: real() + r.elapsed)
    monkeypatch.setattr(store, "_read_system_settings_fresh", read)
    monkeypatch.setattr(llm, "urlopen_no_redirect", send)
    monkeypatch.setattr(metering, "record", lambda *a, **k: r.usage.append(a))
    return r


def test_settings_reread_time_is_taken_from_the_wait(env):
    env.read_sec = 4.0
    vectors, failure = embeddings.embed_with_failure(["架空の文"], dict(CONFIG))
    assert vectors and failure is None
    assert 0 < env.limits[0]["connect_timeout"] <= 10 and 0 < env.limits[0]["statement_timeout_ms"] <= 10_000
    assert 0 < env.timeouts[0] <= 6


def test_nothing_is_sent_after_the_wait_is_used_up_and_it_recovers(env):
    env.read_sec = 11.0
    vectors, failure = embeddings.embed_with_failure(["架空の文"], dict(CONFIG))
    assert vectors is None and failure.kind == "deadline"
    assert env.timeouts == [] and env.usage == [] and len(env.limits) == 1

    env.read_sec = 0.0
    assert embeddings.embed_with_failure(["架空の文"], dict(CONFIG))[0] and len(env.timeouts) == 1
