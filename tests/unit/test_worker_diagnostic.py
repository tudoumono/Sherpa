"""見本の依頼と通常の仕事を混ぜず、今回の返事だけを受け取る。"""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from sherpa import answer_diagnostic, app_version, ocr_diagnostics, ops_checks, store
from sherpa.ingest import ocr_engine, ocr_memgate
from sherpa.store import ocr_jobs, worker_diagnostic as relay


@pytest.fixture
def engine(monkeypatch):
    store._ensure()
    monkeypatch.delenv("SHERPA_OCR_ENABLED", raising=False)
    monkeypatch.setattr(store, "get_system_settings", lambda: {"ocr_enabled": True})
    monkeypatch.setattr(ocr_diagnostics, "_POLL", 0.02)
    profile = ocr_engine.profile_hash()
    worker_id = uuid.uuid4().hex
    ocr_jobs.record_worker_heartbeat(worker_id, engine_profile_hash=profile, available=True,
                                     unavailable_reason=None, model_hashes_valid=True, status="idle")
    try:
        yield Mock(engine_profile_hash=profile, loaded=True)
    finally:
        with store._connect() as conn:
            conn.execute("DELETE FROM ocr_worker_heartbeats WHERE worker_id=%s", (worker_id,))


def test_fresh_pdf_result_and_worker_isolation(engine):
    engine.predict_monitored.return_value = ocr_engine.OCRPrediction(
        [ocr_engine.EngineLine("みどり GREEN 357", 1, [0, 0, 10, 10], "example")])
    gate = Mock()
    gate.check.return_value = ocr_memgate.GO
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(ocr_diagnostics.run, ["pdf"], {"ocr_enabled": True})
        for _ in range(60):
            if ocr_diagnostics.serve_pending(engine, gate, threading.Event(), lambda _: None, 10):
                break
            threading.Event().wait(0.01)
        row, = future.result(timeout=3)
    assert row["status"] == "ok" and "みどり GREEN 357" in row["reason"]
    engine.predict_monitored.assert_called_once()
    assert not relay.claim(engine.engine_profile_hash)


def test_no_reuse_after_timeout_or_setting_change(engine):
    key = uuid.uuid4().hex
    assert relay.submit(key, "image", engine.engine_profile_hash, -1)
    assert not relay.claim(engine.engine_profile_hash)
    assert not relay.read(key)
    newer = uuid.uuid4().hex
    assert relay.submit(newer, "image", engine.engine_profile_hash, 10)
    try:
        relay.clear(key)
        assert not relay.submit(key, "image", engine.engine_profile_hash, 10)
        relay.finish(key, {"status": "ok"})
        assert not relay.read(newer)["result"]
        assert ocr_diagnostics.run(["image"], {"ocr_enabled": False})[0]["status"] == "incomplete"
    finally:
        relay.clear(newer)


def test_answer_reply_uses_current_version_and_request_only():
    store._ensure()
    assert not ops_checks.investigation_checks(ops_checks.select_items(["worker.answer_loop"]))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(answer_diagnostic.probe)
        for _ in range(50):
            answer_diagnostic.respond("wrong-version")
            with store._connect() as conn:
                row = conn.execute("SELECT claimed FROM worker_diagnostic WHERE kind='answer'").fetchone()
            if row:
                assert not row["claimed"]
                break
            threading.Event().wait(0.01)
        answer_diagnostic.respond(app_version.current())
        assert future.result(timeout=3)["status"] == "ok"


@pytest.mark.slow
def test_diagnostic_does_not_wait_indefinitely_for_table_lock():
    import psycopg

    store._ensure()
    with store._connect() as other:
        other.execute("LOCK TABLE worker_diagnostic IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(psycopg.errors.QueryCanceled):
            relay.read("lock-test")
    assert relay.read("lock-test") is None


@pytest.mark.slow
def test_heartbeat_lock_is_incomplete_and_recovers(engine):
    with store._connect() as other:
        other.execute("LOCK TABLE ocr_worker_heartbeats IN ACCESS EXCLUSIVE MODE")
        result, = ocr_diagnostics.run(["image"], {"ocr_enabled": True})
    assert result["status"] == "incomplete"
    assert result["stages"][0]["label"] == "ワーカーの稼働"
    assert ocr_jobs.worker_availability_summary(engine.engine_profile_hash, timeout=2)["available"]


def test_plugin_read_does_not_accept_an_echo_or_reuse_a_reply(monkeypatch):
    cleared = []
    monkeypatch.setattr(relay, "submit", lambda *_: True)
    monkeypatch.setattr(relay, "clear", cleared.append)
    monkeypatch.setattr(relay, "read", lambda key: {"claimed": True, "result": key})
    assert answer_diagnostic.plugin_revisions() == ("error", {}, {})
    monkeypatch.setattr(relay, "read", lambda key: None)
    assert answer_diagnostic.plugin_revisions() == ("timeout", {}, {})
    monkeypatch.setattr(relay, "read", lambda key: {"claimed": True, "result": {"revisions": {}, "errors": {}}})
    assert answer_diagnostic.plugin_revisions() == ("ok", {}, {})
    monkeypatch.setattr(relay, "submit", lambda *_: False)
    assert answer_diagnostic.plugin_revisions() == ("busy", {}, {})
    assert len(set(cleared)) == 3


@pytest.mark.slow
def test_answer_worker_reloads_plugins_without_restart(tmp_path, monkeypatch):
    from sherpa import chat_extensions

    store._ensure()
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS_DIR", str(tmp_path))
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief")
    folder = tmp_path / "brief"
    folder.mkdir()
    (folder / "manifest.json").write_text(
        '{"version":1,"id":"brief","name":"要約","base":"investigate","action":"生成","message":"要約","fields":[]}',
        encoding="utf-8",
    )
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "manifest.json").write_text((folder / "manifest.json").read_text().replace("brief", "extra"))
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief,extra")
    previous = None
    for prompt in ("要約する", "出典を示す"):
        (folder / "prompt.md").write_text(prompt, encoding="utf-8")
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(answer_diagnostic.plugin_revisions)
            for _ in range(100):
                with store._connect() as conn:
                    row = conn.execute("SELECT request_id FROM worker_diagnostic WHERE kind='answer'").fetchone()
                if row:
                    break
                threading.Event().wait(0.01)
            assert row
            key = row["request_id"]
            answer_diagnostic.respond("wrong-version")
            assert not relay.read(key)["claimed"]
            assert answer_diagnostic.probe()["status"] == "incomplete"
            answer_diagnostic.respond(app_version.current())
            status, revisions, errors = future.result(timeout=3)
            assert errors == {"extra": "prompt.md"}
            assert status == "ok"
            assert revisions == {"brief": chat_extensions.catalog()["brief"].revision}
            assert revisions != previous
            assert not relay.read(key)
            previous = revisions


@pytest.mark.parametrize("expected", [None, "APPLE 246"])
def test_old_sample_success_cannot_confirm_japanese(engine, expected):
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(ocr_diagnostics.run, ["image"], {"ocr_enabled": True})
        for _ in range(60):
            job = relay.claim(engine.engine_profile_hash)
            if job:
                result = {"status": "ok", "stages": [], "reason": "APPLE 246"}
                if expected is not None:
                    result["sample_expected"] = expected
                relay.finish(job["request_id"], result)
                break
            threading.Event().wait(0.01)
        row, = future.result(timeout=3)
    assert row["status"] == "incomplete" and "日本語" in row["reason"]
