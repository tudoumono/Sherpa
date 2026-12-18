"""並列の bulk の送り手（`es.bulk._StreamingBulkSender`）: 1 本でも ES が 429 で断れば、ほかの本の失敗の後でも `es_overloaded` が残り、
送り手のスレッドの中の 429 も見張り（`bulk.watch_refusals`）に届く。外部境界 `es.base._http` だけ差し替える。
"""
from __future__ import annotations

import threading
import time
import urllib.error

import pytest

from sherpa.es import base, bulk


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("/idx/_bulk", code, "err", {}, None)


def _send_two(monkeypatch, first: int, second: int) -> tuple:
    """2 本を並列に送り、1 本目（`first`）が断った後で 2 本目（`second`）が断る。`(送り手の error, 見張りに残った数)`。"""
    both_sent = threading.Barrier(2, timeout=5)
    held: dict = {}

    def fake(method, path, body=None, ndjson=False, timeout=None):
        both_sent.wait()
        if '"a"' in body:
            raise _http(first)
        deadline = time.monotonic() + 5
        while held["sender"].error is None and time.monotonic() < deadline:
            time.sleep(0.001)
        raise _http(second)

    monkeypatch.setattr(base, "_http", fake)
    with bulk.watch_refusals() as refused:
        sender = held["sender"] = bulk._StreamingBulkSender("w", "idx")
        try:
            sender._submit('{"index":{"_id":"a"}}\n{}\n')
            sender._submit('{"index":{"_id":"b"}}\n{}\n')
            sender.drain()
        finally:
            sender.close()
    return sender.error, len(refused)


def test_an_earlier_429_is_not_overwritten_by_a_later_failure(monkeypatch):
    assert _send_two(monkeypatch, 429, 500) == (bulk.OVERLOADED, 1)


def test_a_later_429_wins_over_an_earlier_failure(monkeypatch):
    assert _send_two(monkeypatch, 500, 429) == (bulk.OVERLOADED, 1)


def test_an_item_level_429_reaches_the_watch(monkeypatch):
    monkeypatch.setattr(base, "_http", lambda *a, **k: {"errors": True, "items": [{"index": {"_id": "a", "status": 429}}]})
    with bulk.watch_refusals() as refused:
        sender = bulk._StreamingBulkSender("w", "idx")
        try:
            sender._submit('{"index":{"_id":"a"}}\n{}\n')
            sender.drain()
        finally:
            sender.close()
    assert (sender.error, len(refused)) == (bulk.OVERLOADED, 1)


def _late_429(es, item_level: bool) -> None:
    """偽の ES の断片の bulk のうち、並列に届いた 2 本の 1 本目を 500 で断り、2 本目は 1 本目が断った後でしばらくしてから 429 で断る。"""
    import json
    from _es_doc_fake import _http as http
    real, first_failed, n = es.req, threading.Event(), {"bulk": 0}
    both_sent = threading.Barrier(2, timeout=5)

    def req(method, path, body=None, ndjson=False, timeout=None):
        if method == "POST" and "/_bulk" in path and '"index"' in (body or ""):
            with es._lock:
                n["bulk"] += 1
                k = n["bulk"]
            if k <= 2:
                both_sent.wait()
            if k == 1:
                first_failed.set()
                raise http(path, 500)
            if k == 2:
                first_failed.wait(5)
                time.sleep(0.3)
                if not item_level:
                    raise http(path, 429)
                ids = [json.loads(ln)["index"]["_id"] for ln in body.splitlines() if ln.startswith('{"index"')]
                return {"errors": True, "items": [{"index": {"_id": i, "status": 429}} for i in ids]}
        return real(method, path, body, ndjson, timeout)

    es.req = req


def _small_batches(monkeypatch) -> None:
    monkeypatch.setattr(bulk, "_ES_BULK_PARALLEL", 2)
    monkeypatch.setattr(bulk, "_ES_BULK_BATCH_MAX_DOCS", 1)


@pytest.mark.parametrize("item_level", [True, False], ids=["item_429", "http_429"])
def test_a_late_429_in_the_partial_update_is_not_counted(monkeypatch, tmp_path, item_level):
    from _es_partial_world import Harness, WORLD, seed_world
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    h.update("sig0")
    _small_batches(monkeypatch)
    _late_429(h.es, item_level)
    h.world.text("手順/t00.md", [f"書き換えた {j} 行目" for j in range(200)])
    res = h.update("sig1")
    assert res["error"] == "es_overloaded" and res["update"]["mode"] == "partial", res
    assert h.marks.sets[WORLD]["failures"] == 0


@pytest.mark.parametrize("item_level", [True, False], ids=["item_429", "http_429"])
def test_a_late_429_in_the_full_rebuild_is_es_overloaded(monkeypatch, tmp_path, item_level):
    from _es_partial_world import Harness, seed_world
    h = Harness(monkeypatch, tmp_path)
    seed_world(h.world)
    _small_batches(monkeypatch)
    _late_429(h.es, item_level)
    res = h.update("sig0")
    assert res["error"] == "es_overloaded" and res["update"]["mode"] == "full", res
    assert not any("refresh=true" in p and '"index"' in (b or "") for _m, p, b in h.es.log)   # 失敗した後は残りを送らない
