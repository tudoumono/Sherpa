"""OCR ワーカーの空きメモリの確かめ（`sherpa/ingest/ocr_memgate.py`）。空き・時計・乱数は差し替える。"""
from __future__ import annotations

import logging

import pytest

from sherpa.ingest import ocr_memgate
from sherpa.ingest.ocr_memgate import GO, RELEASE, WAIT, MemGate


class Box:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def _gate(avail, *, clock=None, jitter=0.0, min_free=2048, need=2048, total=16384):
    return MemGate(
        min_free_mb=min_free, need_mb=need, read_available=avail, read_total=lambda: total,
        clock=clock or Box(0.0), jitter=lambda: jitter,
    )


def test_unloaded_worker_starts_only_at_the_start_line():
    avail = Box(4095)
    gate = _gate(avail)
    assert gate.start_mb == 4096
    assert gate.check(False) == WAIT
    avail.value = 4096
    assert gate.check(False) == GO


def test_loaded_worker_keeps_going_between_the_two_lines_and_releases_below_the_yield_line():
    avail = Box(3000)
    gate = _gate(avail)
    assert gate.check(True) == GO  # 譲る線 2048 と始める線 4096 の間
    avail.value = 2047
    assert gate.check(True) == RELEASE
    assert gate.memory_wait is True
    assert gate.fields() == {"memory_wait": True, "mem_available_mb": 2047, "memory_yields": 1, "memory_resumes": 0}
    assert gate.check(False) == WAIT  # 手放した後は始める線を満たすまで取らない


def test_zero_setting_never_reads_or_waits():
    gate = _gate(Box(0), min_free=0)
    assert gate.check(False) == GO and gate.check(True) == GO
    assert gate.fields() == {"memory_wait": False, "mem_available_mb": None, "memory_yields": 0, "memory_resumes": 0}


def test_unreadable_memory_passes_and_warns_only_once(caplog):
    gate = _gate(Box(None))
    with caplog.at_level(logging.WARNING, logger="sherpa"):
        assert [gate.check(False) for _ in range(3)] == [GO, GO, GO]
    assert len([r for r in caplog.records if "ocr_memgate" in r.getMessage()]) == 1
    assert gate.fields() == {"memory_wait": False, "mem_available_mb": None, "memory_yields": 0, "memory_resumes": 0}


def test_coming_back_waits_for_the_jitter_then_looks_again():
    avail, now = Box(100), Box(0.0)
    gate = _gate(avail, clock=now, jitter=10.0)
    assert gate.check(False) == WAIT
    avail.value = 5000
    assert gate.check(False) == WAIT  # 戻った。ばらつきの間は待つ
    assert gate.memory_wait is True
    now.value = 9.9
    assert gate.check(False) == WAIT
    now.value = 10.0
    assert gate.check(False) == GO  # 過ぎた後の空きで通る
    assert gate.memory_wait is False


def test_space_lost_during_the_jitter_goes_back_to_waiting_and_draws_a_new_jitter():
    avail, now = Box(100), Box(0.0)
    jitters = iter([10.0, 5.0])
    gate = MemGate(min_free_mb=2048, need_mb=2048, read_available=avail, read_total=lambda: 16384, clock=now,
                   jitter=lambda: next(jitters))
    gate.check(False)
    avail.value = 5000
    assert gate.check(False) == WAIT
    avail.value = 100
    now.value = 11.0
    assert gate.check(False) == WAIT  # ばらつきが過ぎても、空きが無ければ通さない
    avail.value = 5000
    now.value = 12.0
    assert gate.check(False) == WAIT  # 新しいばらつき（5 秒）の間
    now.value = 17.0
    assert gate.check(False) == GO


def test_need_is_the_container_limit_or_2048(tmp_path):
    v2 = tmp_path / "memory.max"
    v1 = tmp_path / "limit_in_bytes"

    def need(total=16384):
        return ocr_memgate.container_need_mb(total_mb=total, limit_paths=(v2, v1))

    assert need() == 2048  # どちらも読めない
    v2.write_text("max\n")
    assert need() == 2048  # 上限なし
    v2.write_text(str(6144 * 1024 * 1024))
    assert need() == 6144
    assert need(total=4096) == 2048  # 機械の全体以上は上限と見なさない
    v2.unlink()
    v1.write_text(str(3072 * 1024 * 1024))
    assert need() == 3072  # cgroup v1


def test_available_mb_reads_memavailable(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    5120000 kB\n")
    assert ocr_memgate.read_available_mb(meminfo) == 5000
    meminfo.write_text("MemTotal:       16384000 kB\n")
    assert ocr_memgate.read_available_mb(meminfo) is None
    assert ocr_memgate.read_available_mb(tmp_path / "none") is None


def test_min_free_setting_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("SHERPA_OCR_MIN_FREE_MB", "512")
    assert MemGate(need_mb=1024, read_total=lambda: None).start_mb == 1536
    monkeypatch.setenv("SHERPA_OCR_MIN_FREE_MB", "bad")
    assert MemGate(need_mb=1024, read_total=lambda: None).min_free_mb == 2048


class _Workers:
    """同じ空きを見るワーカーの組。モデルを載せているかは決定に合わせて動かす。"""

    def __init__(self, avail, ids):
        self.avail = avail
        self.gates = [_gate(avail) for _ in ids]
        for gate, worker_id in zip(self.gates, ids):
            gate.set_rank(worker_id, list(reversed(ids)))
        self.loaded = [False] * len(ids)

    def step(self, available):
        self.avail.value = available
        decisions = []
        for i, gate in enumerate(self.gates):
            decision = gate.check(self.loaded[i])
            self.loaded[i] = decision == GO or (self.loaded[i] and decision != RELEASE)
            decisions.append(decision)
        return decisions


def test_two_workers_shrink_from_the_highest_rank_and_come_back_from_rank_zero():
    workers = _Workers(Box(0), ["w-a", "w-b"])
    assert [(g.rank, g.yield_mb, g.start_mb) for g in workers.gates] == [(0, 2048, 4096), (1, 4096, 6144)]
    assert workers.step(7000) == [GO, GO]
    assert workers.step(3000) == [GO, RELEASE]  # 順位 1 だけ譲る
    assert workers.step(1500) == [RELEASE, WAIT]  # 両方譲る
    assert workers.step(5000) == [GO, WAIT]  # 順位 0 から戻る
    assert workers.step(7000) == [GO, GO]  # 順位 1 が戻る
    assert [g.fields()["memory_yields"] for g in workers.gates] == [1, 1]
    assert [g.fields()["memory_resumes"] for g in workers.gates] == [1, 1]


def test_values_around_each_line_do_not_flip_every_round():
    workers = _Workers(Box(0), ["w-a", "w-b"])
    workers.step(7000)
    around_yield_1 = [workers.step(v)[1] for v in (4000, 4200, 4000, 4200, 4000)]
    assert around_yield_1 == [RELEASE, WAIT, WAIT, WAIT, WAIT]
    around_start_1 = [workers.step(v)[1] for v in (6200, 6100, 6200, 6100)]
    assert around_start_1 == [GO, GO, GO, GO]  # 載せた後は譲る線までは続ける
    assert workers.gates[1].yields == 1 and workers.gates[1].resumes == 1


def test_answer_reserve_is_never_above_the_rank_zero_yield_line(monkeypatch):
    from sherpa.ingest import mem_guard

    monkeypatch.delenv("SHERPA_OCR_MIN_FREE_MB")
    for total_gb in (16, 64):
        monkeypatch.setattr(mem_guard, "total_bytes", lambda total_gb=total_gb: total_gb * 1024 ** 3)
        gate = MemGate(need_mb=2048, read_available=Box(None), read_total=lambda total_gb=total_gb: total_gb * 1024)
        reserve_mb = mem_guard.free_floor_bytes() // 1024 ** 2
        assert gate.min_free_mb == 2048
        assert reserve_mb <= gate.yield_mb
    assert gate.yield_mb == reserve_mb == 6553  # 64GB では回答用に残す線が OCR の線の下限になる


def test_rank_is_the_position_among_live_workers():
    gate = _gate(Box(5000))
    assert gate.rank == 0  # 初めは 0
    gate.set_rank("w-c", ["w-c", "w-a", "w-b"])
    assert gate.rank == 2
    gate.set_rank("w-c", None)
    assert gate.rank == 2  # 読めなかったときは前の順位
    gate.set_rank("w-c", ["w-a", "w-b"])
    assert gate.rank == 0  # 自分の行がまだ無い


_OCR_SETTINGS = (
    "MODEL", "DET_LIMIT_TYPE", "DET_LIMIT_SIDE_LEN", "MAX_IMAGE_SIDE", "MAX_IMAGE_PIXELS", "REC_BATCH_SIZE",
    "ONEDNN", "MAX_PIXELS", "MAX_INPUT_BYTES",
)


def _gate_from_limit(monkeypatch, avail, *, limit_mb=2048, **settings):
    """必要量を渡さず、コンテナの上限と OCR の設定から線を決める（製品と同じ決め方）。"""
    for name in _OCR_SETTINGS:
        monkeypatch.delenv(f"SHERPA_OCR_{name}", raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(f"SHERPA_OCR_{name}", value)
    monkeypatch.setattr(ocr_memgate, "container_need_mb", lambda *, total_mb: limit_mb)
    return MemGate(min_free_mb=2048, read_available=avail, read_total=lambda: 8192, clock=Box(0.0), jitter=lambda: 0.0)


def test_light_model_starts_on_a_small_machine_and_stays_above_the_yield_line_at_its_measured_peak(monkeypatch):
    avail = Box(3583)
    gate = _gate_from_limit(monkeypatch, avail)
    assert (gate.yield_mb, gate.start_mb) == (2048, 3584)
    assert gate.check(False) == WAIT
    avail.value = 3900
    assert gate.check(False) == GO
    avail.value = 3584 - 1434  # 始める線ちょうどで載せ、実測の最大（約 1.4GB）まで使っても手放さない
    assert gate.check(True) == GO
    avail.value = 2047
    assert gate.check(True) == RELEASE  # 譲る線は変えない


def test_light_model_keeps_the_lines_of_the_second_worker(monkeypatch):
    gate = _gate_from_limit(monkeypatch, Box(0))
    gate.set_rank("w-b", ["w-a", "w-b"])
    assert (gate.yield_mb, gate.start_mb) == (4096, 6144)


@pytest.mark.parametrize(("name", "value"), [
    ("MODEL", "medium"), ("MODEL", "mobile"), ("DET_LIMIT_TYPE", "min"), ("DET_LIMIT_SIDE_LEN", "1281"),
    ("MAX_IMAGE_SIDE", "2561"), ("MAX_IMAGE_PIXELS", "6000001"), ("REC_BATCH_SIZE", "2"), ("ONEDNN", "1"),
    ("MAX_PIXELS", "40000001"), ("MAX_INPUT_BYTES", "67108865"),
])
def test_settings_outside_the_measured_range_keep_the_full_need(monkeypatch, name, value):
    gate = _gate_from_limit(monkeypatch, Box(3900), **{name: value})
    assert gate.start_mb == 4096
    assert gate.check(False) == WAIT


@pytest.mark.parametrize(("limit_mb", "start_mb"), [(4096, 6144), (1024, 3072)])
def test_container_limit_other_than_the_default_is_used_as_is(monkeypatch, limit_mb, start_mb):
    assert _gate_from_limit(monkeypatch, Box(0), limit_mb=limit_mb).start_mb == start_mb
