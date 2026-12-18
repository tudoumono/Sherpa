"""資料フォルダごとの OCR の残り（`sherpa.store.ocr_remaining.summary`）を実 DB で確かめる。

種類の分け方・読まれない行を残りに数えず読めなかったに数えること・取り置きの分を平均に入れないこと・実績が下限に届かないと時間を返さないこと・
OCR が切／ワーカーが 0 本のときに時間を返さないこと・数えている途中・段を出すかを固定する。
"""
from __future__ import annotations

import uuid

import pytest
from psycopg.types.json import Json

from sherpa import store
from sherpa.store import ocr_jobs, ocr_remaining

pytestmark = pytest.mark.unit


@pytest.fixture
def env():
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    world = "test-ocr-left-" + uuid.uuid4().hex
    profile = "sha256:" + uuid.uuid4().hex * 2
    ocr_remaining.clear_cache()
    yield world, profile
    ocr_remaining.clear_cache()
    with ocr_jobs._connect() as connection:
        connection.execute("DELETE FROM ocr_jobs WHERE world=%s OR engine_profile_hash=%s", (world, profile))
        connection.execute("DELETE FROM ocr_documents WHERE world=%s", (world,))
        connection.execute("DELETE FROM ocr_refresh_runs WHERE world=%s", (world,))
        connection.execute("DELETE FROM ocr_worker_heartbeats WHERE engine_profile_hash=%s", (profile,))


_PAGE = {"input_kind": "page_render", "reason_code": "pdf_scan_page", "page_render": {"page_1_based": 1}}
_SCAN_IMAGE = {"input_kind": "asset", "reason_code": "scan_page_image"}
_IMAGE = {"input_kind": "asset", "reason_code": "evidence_raster_asset"}


def _job(world, profile, route, *, status="queued", attempts=0, lease_seconds=None, rel="a.pdf",
         lease_token=None) -> int:
    """仕事の行を 1 つ直接入れる（読む順・振り分けは見ない）。"""
    rid = "r-" + uuid.uuid4().hex
    with ocr_jobs._connect() as connection:
        return connection.execute(
            "INSERT INTO ocr_jobs (world, source_rel_path, source_content_hash, route_manifest_hash, route_input_id, "
            "route_input, engine_profile_hash, status, attempts, lease_token, lease_expires_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, CASE WHEN %s::int IS NULL THEN NULL "
            "ELSE now() + (%s::int * interval '1 second') END) RETURNING id",
            (world, rel, "sha256:" + "b" * 64, "sha256:" + "c" * 64, rid, Json({**route, "route_input_id": rid}),
             profile, status, attempts, lease_token, lease_seconds, lease_seconds),
        ).fetchone()["id"]


def _complete(world, profile, *, ms, cache_hit=False):
    """lease 中の仕事を 1 件作って、読み終えた時間つきで完了を書く。"""
    token = uuid.uuid4().hex
    job_id = _job(world, profile, _IMAGE, status="leased", attempts=1, lease_seconds=60, lease_token=token)
    assert ocr_jobs.complete_job(job_id, token, observation_set_hash="sha256:" + "f" * 64, result_payload={},
                                 cache_hit=cache_hit, processing_ms=ms) is not None
    return job_id


def _worker(profile, *, status="idle"):
    ocr_jobs.record_worker_heartbeat("w-" + uuid.uuid4().hex, engine_profile_hash=profile, available=True,
                                     unavailable_reason=None, model_hashes_valid=True, status=status)


def test_counts_split_by_kind_and_skip_rows_that_will_not_be_read(env):
    world, profile = env
    _job(world, profile, _PAGE)
    _job(world, profile, _SCAN_IMAGE)
    _job(world, profile, _IMAGE)
    _job(world, profile, _IMAGE, status="leased", attempts=1, lease_seconds=60, lease_token="t")
    _job(world, profile, _IMAGE, status="succeeded")
    _job(world, profile, _IMAGE, status="failed")
    _job(world, profile, _PAGE, attempts=3)                         # 試す回数を使い切った行は読まれない
    _job(world, "sha256:" + "0" * 64, _PAGE)                        # ほかの設定の行は読まれない
    _job("other-" + world, profile, _PAGE)                          # ほかの資料フォルダ
    out = ocr_remaining.summary(world, profile, enabled=True)
    assert (out["scan_pages"], out["embedded_images"]) == (2, 2)
    assert (out["done"], out["failed"]) == (1, 2)                     # 試す回数を使い切った行は読めなかったに数える
    assert out["counted"] is True and out["shown"] is True and out["counting"] is False


def test_cache_hits_are_not_averaged_and_time_waits_for_enough_samples(env):
    world, profile = env
    _job(world, profile, _PAGE)
    _job(world, profile, _IMAGE)
    _worker(profile)
    _worker(profile)
    _worker(profile, status="stopping")                             # 止まる途中のワーカーは数えない
    hit = _complete(world, profile, ms=999_000, cache_hit=True)
    for _ in range(ocr_remaining.MIN_SAMPLES - 1):
        _complete(world, profile, ms=4000)
    with ocr_jobs._connect() as connection:
        assert connection.execute("SELECT processing_ms FROM ocr_jobs WHERE id=%s", (hit,)).fetchone()["processing_ms"] is None
    out = ocr_remaining.summary(world, profile, enabled=True)
    assert out["samples"] == ocr_remaining.MIN_SAMPLES - 1 and out["workers"] == 2
    assert out["seconds_per_item"] is None and out["eta_seconds"] is None

    _complete(world, profile, ms=4000)
    ocr_remaining.clear_cache()
    out = ocr_remaining.summary(world, profile, enabled=True)
    assert out["samples"] == ocr_remaining.MIN_SAMPLES
    assert out["seconds_per_item"] == pytest.approx(4.0)
    assert out["eta_seconds"] == pytest.approx(2 * 4.0 / 2)


def test_no_time_when_ocr_is_off_or_no_worker_runs(env):
    world, profile = env
    _job(world, profile, _IMAGE)
    for _ in range(ocr_remaining.MIN_SAMPLES):
        _complete(world, profile, ms=3000)
    out = ocr_remaining.summary(world, profile, enabled=True)
    assert out["workers"] == 0 and out["seconds_per_item"] == pytest.approx(3.0) and out["eta_seconds"] is None
    _worker(profile)
    ocr_remaining.clear_cache()
    off = ocr_remaining.summary(world, profile, enabled=False)
    assert off["shown"] is True and off["enabled"] is False and off["eta_seconds"] is None
    assert off["embedded_images"] == 1


def test_section_is_hidden_only_for_unused_world_with_ocr_off(env):
    world, profile = env
    assert ocr_remaining.summary(world, profile, enabled=False)["shown"] is False
    ocr_remaining.clear_cache()
    on = ocr_remaining.summary(world, profile, enabled=True)
    assert on["shown"] is True and (on["scan_pages"], on["embedded_images"]) == (0, 0)
    _job(world, profile, _IMAGE, status="succeeded")
    ocr_remaining.clear_cache()
    assert ocr_remaining.summary(world, profile, enabled=False)["shown"] is True


def test_refresh_run_in_progress_marks_counting(env):
    world, profile = env
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_refresh_runs (world, canonical_generation_id, engine_profile_hash, status) "
            "VALUES (%s,%s,%s,'queued')", (world, "g-" + uuid.uuid4().hex, profile))
    out = ocr_remaining.summary(world, profile, enabled=False)
    assert out["counting"] is True and out["shown"] is True


def test_refresh_runs_that_will_not_run_do_not_mark_counting(env):
    world, profile = env
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_refresh_runs (world, canonical_generation_id, engine_profile_hash, status) "
            "VALUES (%s,%s,%s,'queued')", (world, "g-" + uuid.uuid4().hex, "sha256:" + "0" * 64))
        connection.execute(
            "INSERT INTO ocr_refresh_runs (world, canonical_generation_id, engine_profile_hash, status, attempts) "
            "VALUES (%s,%s,%s,'queued',3)", (world, "g-" + uuid.uuid4().hex, profile))
    assert ocr_remaining.summary(world, profile, enabled=True)["counting"] is False


def test_no_time_while_nothing_is_left_to_read(env):
    world, profile = env
    _worker(profile)
    for _ in range(ocr_remaining.MIN_SAMPLES):
        _complete(world, profile, ms=3000)
    out = ocr_remaining.summary(world, profile, enabled=True)
    assert out["seconds_per_item"] == pytest.approx(3.0) and out["eta_seconds"] is None


def test_failed_count_is_remembered_and_not_run_twice_at_once(env, monkeypatch):
    import threading
    import time

    world, profile = env
    calls = []

    def broken_connect():
        calls.append(1)
        time.sleep(0.1)
        raise OSError("DB に届かない")

    monkeypatch.setattr(ocr_remaining, "_connect", broken_connect)
    errors = []

    def ask():
        try:
            ocr_remaining.summary(world, profile, enabled=True)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    ask()
    assert len(calls) == 1 and len(errors) == 5
