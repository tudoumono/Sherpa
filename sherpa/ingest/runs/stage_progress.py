"""段の表示名と、取り込みの回の進み具合・段ごとの時間の書き込み。"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from ... import store
from .. import substage

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


# 段の表示名（内部段キー→利用者向け平文）。`ingest_runs.progress` へ書き込み、`GET /worlds/{wid}/status` が実行中 run の進捗として返す
STAGE_LABELS = {
    "accepted": "受け付けました",
    "scanning": "フォルダを確認中",
    "office_md": "旧形式を新形式へ変換し、読める写し（MD）・検索用データを作成中",
    "rag_refresh": "検索用データを作り直し中",
    "graph_build": "関係グラフを構築中",
    "es_index": "全文索引に登録し、ベクトル化中",
    "finalize": "仕上げ中",
    "deleting": "検索用データを削除しています",
}


class _RunProgress:
    """`ingest_runs.progress` の書き手。段（stage）と、その中の小さな段（`substage`）を 1 つの辞書にして書く。記録の失敗で取り込みを止めない。"""

    def __init__(self, run_id, world, *, fail_note: str):
        self.run_id = run_id
        self.world = world
        self.fail_note = fail_note
        self.stage = None
        self.done = None
        self.total = None
        self.step: dict = {}
        self._lock = threading.Lock()

    def set_stage(self, stage, done=None, total=None) -> None:
        if stage != self.stage:
            substage.end(quiet=True)       # 先に閉じる（ロックの順序: substage → この書き手）
        with self._lock:
            if stage != self.stage:
                self.step = {}
            self.stage, self.done, self.total = stage, done, total
        self._flush()

    def set_step(self, info) -> None:
        with self._lock:
            self.step = dict(info or {})
        self._flush()

    def stage_label(self) -> str:
        return STAGE_LABELS.get(self.stage, self.stage or "")

    def attach(self) -> None:
        substage.bind(self.set_step, self.stage_label)

    def _flush(self) -> None:
        if self.run_id is None or self.stage is None:
            return
        with self._lock:
            payload = {"stage": self.stage, "stage_label": self.stage_label(),
                       "done": self.done, "total": self.total, **self.step,
                       "updated_at": datetime.now(timezone.utc).isoformat()}
        try:
            store.update_ingest_run_progress(self.run_id, payload)
        except Exception:
            _log.warning("進捗の記録に失敗しました（%s）: world=%s stage=%s",
                         self.fail_note, self.world, self.stage, exc_info=True)



class StageClock:
    """1 回の段ごとの時間（`timings`）を測り、段に入るたびに回の進み具合を書く（書けなくても回は続ける）。`extra` は進み具合に足す欄。"""

    def __init__(self, world: str, run_id: int, *, what: str, extra: dict | None = None):
        self.world, self.run_id, self.what, self.extra = world, run_id, what, extra or {}
        self.timings: dict = {}
        self._current: tuple[str | None, float] = (None, 0.0)

    def enter(self, stage: str | None) -> None:
        """今の段を閉じて `stage` に入る（None なら閉じるだけ）。"""
        now = datetime.now(timezone.utc).isoformat()
        if self._current[0] is not None:
            self.timings[self._current[0]].update(
                finished_at=now, elapsed_ms=round((time.monotonic() - self._current[1]) * 1000))
        self._current = (stage, time.monotonic())
        if stage is None:
            return
        self.timings[stage] = {"started_at": now, "finished_at": None, "elapsed_ms": None}
        try:
            store.update_ingest_run_progress(self.run_id, {
                "stage": stage, "stage_label": STAGE_LABELS.get(stage, stage), "done": None, "total": None,
                "updated_at": now, **self.extra})
        except Exception:
            _log.warning("進捗の記録に失敗しました（%s自体は継続）: world=%s stage=%s", self.what, self.world, stage,
                         exc_info=True)

# 逐次進捗の書き込み間隔（office_md 段の per-file 進捗をこの件数ごとに間引く）。最初（0件）と最後（総数一致）は必ず書く
_PROGRESS_FILE_INTERVAL = 100
_STAGE_SNAPSHOT_INTERVAL_SEC = 60.0


class _StageTimingWriter:
    """段の境界と、実行中の段の周期観測（60 秒ごと）を `extraction_snapshot` へ残す。"""

    def __init__(self, run_id, world):
        self.run_id = run_id
        self.world = world
        self.timings: dict = {}
        self._started_mono: dict = {}
        self._current = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._extra: Callable[[], dict] = lambda: {}
        self._thread = None
        if run_id is not None:
            self._thread = threading.Thread(target=self._heartbeat, name="ingest-stage-timing", daemon=True)
            self._thread.start()

    def set_extra_provider(self, provider: Callable[[], dict]) -> None:
        self._extra = provider

    def start(self, stage: str) -> None:
        with self._lock:
            if stage == self._current:
                return
            self._close_locked()
            now = datetime.now(timezone.utc).isoformat()
            self.timings[stage] = {"started_at": now, "observed_at": now,
                                   "finished_at": None, "elapsed_ms": 0}
            self._started_mono[stage] = time.monotonic()
            self._current = stage
        self.persist()

    def finish(self) -> None:
        with self._lock:
            self._close_locked()

    def replace_completed(self, stage: str, *, started_at: str, finished_at: str,
                          elapsed_ms: int) -> None:
        """呼び出し元で既に終えた段の実測へ、仮の段時刻を置き換える。"""
        with self._lock:
            self.timings[stage] = {"started_at": started_at, "observed_at": finished_at,
                                   "finished_at": finished_at, "elapsed_ms": elapsed_ms}
        self.persist()

    def snapshot(self) -> dict:
        with self._lock:
            out = {key: dict(value) for key, value in self.timings.items()}
            stage = self._current
            if stage is not None and out[stage]["finished_at"] is None:
                out[stage]["observed_at"] = datetime.now(timezone.utc).isoformat()
                out[stage]["elapsed_ms"] = round((time.monotonic() - self._started_mono[stage]) * 1000)
            return out

    def persist(self) -> None:
        if self.run_id is None:
            return
        payload = self.payload()
        try:
            store.update_ingest_run_snapshot(self.run_id, payload)
        except Exception:
            _log.warning("段の時刻の記録に失敗しました（取り込み自体は継続）: world=%s", self.world,
                         exc_info=True)

    def payload(self) -> dict:
        payload = dict(self._extra() or {})
        payload["stage_timings"] = self.snapshot()
        return payload

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _close_locked(self) -> None:
        stage = self._current
        if stage is None or self.timings[stage]["finished_at"] is not None:
            return
        now = datetime.now(timezone.utc).isoformat()
        self.timings[stage]["observed_at"] = now
        self.timings[stage]["finished_at"] = now
        self.timings[stage]["elapsed_ms"] = round((time.monotonic() - self._started_mono[stage]) * 1000)

    def _heartbeat(self) -> None:
        while not self._stop.wait(_STAGE_SNAPSHOT_INTERVAL_SEC):
            self._heartbeat_once()

    def _heartbeat_once(self) -> None:
        with self._lock:
            running = (self._current is not None
                       and self.timings[self._current]["finished_at"] is None)
        if running:
            self.persist()


_stage_writers = threading.local()


def _stage_writer_mark() -> int:
    writers = getattr(_stage_writers, "items", None)
    if writers is None:
        writers = []
        _stage_writers.items = writers
    return len(writers)


def _track_stage_writer(writer: _StageTimingWriter) -> None:
    _stage_writers.items.append(writer)


def _close_stage_writers(mark: int) -> None:
    writers = _stage_writers.items
    while len(writers) > mark:
        writers.pop().close()
