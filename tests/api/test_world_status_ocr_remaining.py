"""`GET /worlds/{wid}/status` の `ocr_remaining`: OCR の残りを数え損ねても、状況の応答全体は落とさない。"""
from __future__ import annotations

import psycopg
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(auth_disabled, monkeypatch):
    from _run_status_view import status_view
    from sherpa import corpus_docs, store
    from sherpa.api import app
    monkeypatch.setattr(store, "get_recent_es_attempts", lambda wid, limit=200: [])
    monkeypatch.setattr(store, "get_latest_run_status", lambda wid, limit=200: status_view(None))
    monkeypatch.setattr(store, "get_latest_published_run_summary", lambda wid: None)
    monkeypatch.setattr(store, "get_latest_es_run_summary", lambda wid: None)
    return TestClient(app, raise_server_exceptions=False), corpus_docs


def test_status_survives_ocr_count_failure(client, monkeypatch, tmp_path):
    from sherpa import store
    from sherpa.store import ocr_remaining
    http, corpus_docs = client
    monkeypatch.setattr(store, "get_world_status_row", lambda wid: {
        "world_id": wid, "root_path": str(tmp_path), "label": None, "last_synced_at": None,
        "last_scan_report": corpus_docs.empty_scan_report(), "last_scan_report_at": None})

    def _timeout(world, profile):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    monkeypatch.setattr(ocr_remaining, "_measure", _timeout)
    ocr_remaining.clear_cache()
    r = http.get("/worlds/w1/status")
    assert r.status_code == 200, r.text
    assert r.json()["ocr_remaining"]["counted"] is False
