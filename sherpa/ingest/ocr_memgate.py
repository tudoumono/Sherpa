"""OCR ワーカーのメモリの手放しと、仕事を取る前の空きメモリの確かめ。

設計: docs/design/operations.md「OCR はメモリが足りないときどうなるか」
"""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path
from typing import Any, Callable

from ..env_int import env_int
from . import mem_free, ocr_settings

_log = logging.getLogger("sherpa")

MEMINFO = mem_free.MEMINFO
CGROUP_V2_LIMIT = Path("/sys/fs/cgroup/memory.max")
CGROUP_V1_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
DEFAULT_NEED_MB = 2048
# 設計: docs/design/operations.md「OCR はメモリが足りないときどうなるか」
LIGHT_START_NEED_MB = 1536
_MB = 1024 ** 2
MAX_JITTER_SECONDS = 30.0

GO = "go"
WAIT = "wait"
RELEASE = "release"


def _idle_unload_seconds() -> int:
    """SHERPA_OCR_IDLE_UNLOAD_SECONDS。待ちがこの秒数続いたらモデルを手放す。既定 300・0 で無効・読めない値は既定。"""
    return env_int("SHERPA_OCR_IDLE_UNLOAD_SECONDS", 300, 0, 604800)


class IdleUnload:
    """仕事の無い待ちが続いたら推論の子プロセス（モデルを載せたメモリ）を手放す。

    手放した後の最初の仕事は `PaddleProcessSupervisor._start` が読み込み直す。時計は注入できる。
    """

    def __init__(self, seconds: int, *, clock: Callable[[], float] = time.monotonic):
        self.seconds = seconds
        self._clock = clock
        self._idle_since: float | None = None
        self.unloaded = False

    def worked(self) -> None:
        """仕事を取った（待ちが途切れた）。"""
        self._idle_since = None
        self.unloaded = False

    def released(self, engine: Any) -> None:
        """空きメモリの不足でモデルを手放した。待ちの数え方と食い違わないよう手放し済みにする。"""
        engine.close()
        self.unloaded = True

    def idle(self, engine: Any) -> bool:
        """待ちを 1 回数える。今回手放したときだけ True。"""
        if self.seconds <= 0 or self.unloaded:
            return False
        now = self._clock()
        if self._idle_since is None:
            self._idle_since = now
            return False
        if now - self._idle_since < self.seconds:
            return False
        engine.close()
        self.unloaded = True
        return True


def read_available_mb(path: Path = MEMINFO) -> int | None:
    """`MemAvailable`（MB）。読めない・項目が無いときは None。"""
    return mem_free.meminfo_mb("MemAvailable", path)


def read_total_mb(path: Path = MEMINFO) -> int | None:
    """`MemTotal`（MB）。読めない・項目が無いときは None。"""
    return mem_free.meminfo_mb("MemTotal", path)


def container_need_mb(
    *, total_mb: int | None = None, limit_paths: tuple[Path, ...] = (CGROUP_V2_LIMIT, CGROUP_V1_LIMIT),
) -> int:
    """1 本の必要量＝自分のコンテナのメモリの上限（MB）。上限が無い・読めない・機械の全体以上なら 2048。"""
    total = total_mb if total_mb is not None else mem_free.meminfo_mb("MemTotal")
    for path in limit_paths:
        try:
            raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        mb = int(raw) // (1024 * 1024) if raw.isdigit() else 0
        if mb <= 0 or (total is not None and mb >= total):
            return DEFAULT_NEED_MB
        return mb
    return DEFAULT_NEED_MB


def _light_settings() -> bool:
    """必要量を実測で確かめた軽い設定の範囲か（`scripts/lib/mem_budget.sh` の `_mb_ocr_light` と同じ条件）。"""
    return (
        ocr_settings.model_set() is ocr_settings.OCR_MODEL_SETS["small"]
        and ocr_settings.det_limit_type() == "max"
        and ocr_settings.det_limit_side_len() <= 1280
        and ocr_settings.max_image_side() <= 2560
        and ocr_settings.max_image_pixels() <= 6_000_000
        and ocr_settings.rec_batch_size() == 1
        and not ocr_settings.onednn()
        and ocr_settings.max_input_pixels() <= 40_000_000
        and ocr_settings.max_input_bytes() <= 64 * _MB
    )


def light_start_need_mb(need_mb: int) -> int:
    """順位 0 が始めるときに見込む量（MB）。軽い設定なら実測の枠。2048 より大きい上限が決められた環境はその値のまま。"""
    if need_mb <= DEFAULT_NEED_MB and _light_settings():
        return min(need_mb, LIGHT_START_NEED_MB)
    return need_mb


class MemGate:
    """仕事を取る前の確かめ（確かめる場所は主ループの 1 か所だけ）。

    順位 r のワーカーの譲る線＝max(設定, 回答用に残す線)＋r×1 本の必要量、始める線＝譲る線＋1 本の必要量
    （順位 0 だけは `light_start_need_mb`）。
    ① 設定 0・空きを読めない環境は常に通す（読めない環境は最初の 1 回だけ警告）
    ② モデルを載せていない: 空き ≥ 始める線なら通す
    ③ モデルを載せている: 空き ≥ 譲る線なら通す。下回れば手放して待つ
    ④ 待ちから戻るときは 0〜30 秒のばらつきの間「待つ」を返し、過ぎた後の空きで決める
    時計・乱数・空きと全体の読み口は注入できる。
    """

    def __init__(
        self,
        *,
        min_free_mb: int | None = None,
        need_mb: int | None = None,
        read_available: Callable[[], int | None] = read_available_mb,
        read_total: Callable[[], int | None] = read_total_mb,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = lambda: random.uniform(0.0, MAX_JITTER_SECONDS),
    ):
        self.min_free_mb = env_int("SHERPA_OCR_MIN_FREE_MB", 2048, 0, 1048576) if min_free_mb is None else min_free_mb
        total_mb = read_total()
        self.need_mb = container_need_mb(total_mb=total_mb) if need_mb is None else need_mb
        self.start_need_mb = light_start_need_mb(self.need_mb) if need_mb is None else need_mb
        self.reserve_mb = mem_free.answer_reserve_bytes(total_mb * _MB) // _MB if total_mb else 0
        self.rank = 0
        self._read = read_available
        self._clock = clock
        self._jitter = jitter
        self._warned = False
        self._yielded = False
        self._resume_at: float | None = None
        self.memory_wait = False
        self.available_mb: int | None = None
        self.yields = 0
        self.resumes = 0

    @property
    def yield_mb(self) -> int:
        """譲る線（MB）。"""
        return max(self.min_free_mb, self.reserve_mb) + self.rank * self.need_mb

    @property
    def start_mb(self) -> int:
        """始める線（MB）。"""
        return self.yield_mb + (self.start_need_mb if self.rank == 0 else self.need_mb)

    def set_rank(self, worker_id: str, live_worker_ids: list[str] | None) -> None:
        """順位＝生きているワーカーを worker_id の順に並べた中の自分の位置。読めなかった（None）ときは前の順位のまま・自分が無ければ 0。"""
        if live_worker_ids is None:
            return
        ordered = sorted(set(live_worker_ids))
        self.rank = ordered.index(worker_id) if worker_id in ordered else 0

    def fields(self) -> dict[str, Any]:
        """生存の記録（heartbeat の metadata）に載せる値。"""
        return {
            "memory_wait": self.memory_wait, "mem_available_mb": self.available_mb,
            "memory_yields": self.yields, "memory_resumes": self.resumes,
        }

    def check(self, loaded: bool) -> str:
        """GO（仕事を取る）・WAIT（取らずに待つ）・RELEASE（モデルを手放して待つ）のどれかを返す。"""
        self.memory_wait = False
        if self.min_free_mb <= 0:
            self.available_mb = None
            return GO
        self.available_mb = self._read()
        if self.available_mb is None:
            if not self._warned:
                self._warned = True
                _log.warning("ocr_memgate: 空きメモリ（MemAvailable）を読めないため、空きを見ずに動きます")
            return GO
        if self.available_mb < (self.yield_mb if loaded else self.start_mb):
            if not self._yielded:
                self.yields += 1
            self._yielded, self._resume_at, self.memory_wait = True, None, True
            return RELEASE if loaded else WAIT
        if self._yielded:
            now = self._clock()
            if self._resume_at is None:
                self._resume_at = now + self._jitter()
            if now < self._resume_at:
                self.memory_wait = True
                return WAIT
            self._yielded, self._resume_at = False, None
            self.resumes += 1
        return GO
