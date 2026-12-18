"""OCR ワーカーの主ループと空きメモリの確かめの組み込み（判定そのものは test_ocr_memgate.py）。"""
from __future__ import annotations

import json
import signal
from pathlib import Path

from sherpa.ingest import ocr_memgate, ocr_engine, ocr_worker


def _run_main(monkeypatch, tmp_path: Path, decisions: list[str], argv: list[str], min_free_mb: int = 0,
              events: list | None = None):
    availability = ocr_engine.OCRAvailability(
        available=True, unavailable_reason=None, model_hashes_valid=True, cache_home=str(tmp_path),
        paddleocr_version="3.7.0", paddlepaddle_version="3.3.0", pypdfium2_version="5.11.0",
        pillow_version="12.3.0", model_hashes={}, engine_profile_hash=ocr_engine.profile_hash(),
    )
    handlers: dict[int, object] = {}
    calls = {"run_once": 0, "refresh": 0, "closes": 0}
    beats: list[dict] = []
    queue_ = iter(decisions)

    class FakeSupervisor:
        engine_profile_hash = ocr_engine.profile_hash()
        loaded = True

        def __init__(self, cache_home):
            pass

        def close(self):
            calls["closes"] += 1

    class ScriptedGate:
        memory_wait = False
        available_mb = 1234

        def fields(self):
            return {"memory_wait": self.memory_wait, "mem_available_mb": self.available_mb}

        def set_rank(self, worker_id, live_worker_ids):
            pass

        def check(self, loaded):
            if events is not None:
                events.append("check")
            decision = next(queue_, None)
            if decision is None:
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                return ocr_memgate.WAIT
            self.memory_wait = decision != ocr_memgate.GO
            return decision

    ScriptedGate.min_free_mb = min_free_mb

    def fake_run_once(*args, **kwargs):
        calls["run_once"] += 1
        return ocr_worker.WorkerResult(status="idle")

    def fake_refresh(*args, **kwargs):
        calls["refresh"] += 1
        return ocr_worker.RefreshWorkerResult(status="idle")

    def fake_signal(signum, handler):
        previous = handlers.get(signum, signal.SIG_DFL)
        handlers[signum] = handler
        return previous

    monkeypatch.setattr(ocr_worker.signal, "signal", fake_signal)
    monkeypatch.setattr(ocr_engine, "paddle_availability", lambda cache: availability)
    monkeypatch.setattr(ocr_engine, "PaddleProcessSupervisor", FakeSupervisor)
    monkeypatch.setattr(ocr_worker.ocr_memgate, "MemGate", ScriptedGate)
    monkeypatch.setattr(
        ocr_worker, "_runtime_callbacks",
        lambda: (
            lambda *args: True, lambda *args: True, lambda *args: None, lambda *args: tmp_path,
            lambda *args: tmp_path, lambda *args: tmp_path, lambda *args: None,
        ),
    )
    monkeypatch.setattr(ocr_worker, "run_once", fake_run_once)
    monkeypatch.setattr(ocr_worker, "run_refresh_once", fake_refresh)
    monkeypatch.setattr(ocr_worker.ocr_documents, "list_unpublished_documents", lambda **kwargs: [])
    monkeypatch.setattr(
        ocr_worker.ocr_jobs, "record_worker_heartbeat",
        lambda *args, **kwargs: (events.append(("beat", kwargs["status"])) if events is not None else None)
        or beats.append(kwargs["metadata"]) or {},
    )
    monkeypatch.setattr(ocr_worker.ocr_jobs, "retire_other_profile_work", lambda *args, **kwargs: {})
    code = ocr_worker.main(["--worker-id", "test-worker", "--poll-seconds", "0.001", *argv])
    return code, calls, beats


def test_waiting_skips_run_once_but_keeps_refresh_and_releases_the_model(monkeypatch, tmp_path, capsys):
    code, calls, beats = _run_main(
        monkeypatch, tmp_path, [ocr_memgate.WAIT, ocr_memgate.WAIT, ocr_memgate.RELEASE, ocr_memgate.GO], [],
    )
    assert code == 0
    assert calls["run_once"] == 1  # 取るのは「通す」の 1 回だけ
    assert calls["refresh"] >= 4  # 待ちの間も積む処理は動く
    assert calls["closes"] == 2  # 手放して待つ 1 回 + 終了時の後始末
    printed = [json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()]
    assert printed == ["memory_wait", "idle", "memory_wait"]  # 待ちは続く間に 1 回だけ出る（状態が変わったときだけ）
    assert any(beat["memory_wait"] is True and beat["mem_available_mb"] == 1234 for beat in beats)
    assert any(beat["idle_unloaded"] is True for beat in beats)


def test_first_job_waits_one_heartbeat_and_reads_the_rank_again_when_memory_is_watched(monkeypatch, tmp_path):
    events: list = []
    monkeypatch.setattr(ocr_worker.ocr_jobs, "live_worker_ids", lambda *args, **kwargs: ["test-worker"])
    code, calls, _beats = _run_main(monkeypatch, tmp_path, [ocr_memgate.GO], ["--heartbeat-seconds", "0.01"],
                                    min_free_mb=2048, events=events)
    assert code == 0 and calls["run_once"] == 1
    assert events[:3] == [("beat", "starting"), ("beat", "starting"), "check"]  # 最初の確かめの前に順位を読み直す


def test_first_job_does_not_wait_when_memory_is_not_watched(monkeypatch, tmp_path):
    events: list = []
    _run_main(monkeypatch, tmp_path, [ocr_memgate.GO], [], events=events)
    assert events[:2] == [("beat", "starting"), "check"]


def test_once_ends_with_success_while_waiting_for_memory(monkeypatch, tmp_path):
    code, calls, _beats = _run_main(monkeypatch, tmp_path, [ocr_memgate.WAIT], ["--once"])
    assert code == 0
    assert calls["run_once"] == 0 and calls["refresh"] == 1


def test_rank_is_read_again_with_each_heartbeat_and_kept_when_the_db_cannot_be_read(monkeypatch, tmp_path):
    import psycopg

    availability = ocr_engine.OCRAvailability(
        available=True, unavailable_reason=None, model_hashes_valid=True, cache_home=str(tmp_path),
        paddleocr_version="3.7.0", paddlepaddle_version="3.3.0", pypdfium2_version="5.11.0",
        pillow_version="12.3.0", model_hashes={}, engine_profile_hash=ocr_engine.profile_hash(),
    )
    gate = ocr_memgate.MemGate(min_free_mb=2048, need_mb=2048, read_available=lambda: 5000, read_total=lambda: 16384)
    answers = iter([psycopg.OperationalError("down"), ["w-a", "w-b"], psycopg.OperationalError("down"), ["w-b"]])
    windows: list[float] = []

    def live(profile, *, within_seconds):
        windows.append(within_seconds)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(ocr_worker.ocr_jobs, "record_worker_heartbeat", lambda *args, **kwargs: {})
    monkeypatch.setattr(ocr_worker.ocr_jobs, "live_worker_ids", live)
    heartbeat = ocr_worker._heartbeat_recorder("w-b", availability, ocr_worker.IdleUnload(300), gate, 15.0)
    ranks = []
    for _ in range(4):
        heartbeat("idle")
        ranks.append(gate.rank)
    assert ranks == [0, 1, 1, 0]  # 初めは 0・読めないときは前の順位のまま
    assert windows == [45.0] * 4  # 記録の間隔の 3 倍
