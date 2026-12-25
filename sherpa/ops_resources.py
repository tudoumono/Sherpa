"""サーバーと Slouch の計測・ワーカーの稼働確認。"""
from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from . import check_steps as steps
from . import app_version, log_setup, worlds
from .ingest import ocr_engine, ocr_switch, worker_status
from .store import chat_runs, ocr_jobs, workers

WORKERS = {"answer": "回答", "ingest": "取り込み", "ocr": "OCR"}
_PID_FILES = {"ingest": ("ingest-worker", b"run-ingest-worker"), "answer": ("answer-worker", b"sherpa.answer_worker"),
              "mcp": ("mcp", b"sherpa.mcp_http")}
_swap_lock = threading.Lock()
_previous_swap = None


def ocr_state(enabled: bool, summary: dict) -> tuple[str, str]:
    if not enabled:
        return "skipped", "設定で停止中"
    if summary.get("unavailable_reason") == "schema_not_ready":
        return "incomplete", "心拍の記録を取得できません"
    if summary.get("unavailable_reason") == "samples_only":
        return "ok", "見本専用。資料登録後に make up を実行してください"
    if not summary.get("available"):
        return "ng", "15分以内の応答なし" if not summary.get("workers") else "使用可能なモデルがありません"
    states = []
    for row in summary["workers"]:
        if not row["available"] or not row["model_hashes_valid"]:
            states.append("利用不可")
        elif (row.get("metadata") or {}).get("memory_wait"):
            states.append("空きメモリ待ち")
        elif (row.get("metadata") or {}).get("idle_unloaded"):
            states.append("待機中（モデル解放済み）")
        else:
            states.append({"idle": "待機中", "starting": "起動中", "stopping": "停止中",
                           "memory_wait": "空きメモリ待ち"}.get(row["status"], "応答あり"))
    return "ok", "・".join(states)


def _worker(role: str) -> tuple[str, str, int | None]:
    if role == "ocr":
        steps.begin("OCR 設定", "稼働記録", "ワーカーの応答", "モデルの利用可否")
        enabled = ocr_switch.enabled()
        if enabled:
            steps.advance("OCR が有効です。")
        summary = ocr_jobs.worker_availability_summary(ocr_engine.profile_hash(), timeout=2) if enabled else {}
        if enabled and summary.get("unavailable_reason") != "schema_not_ready":
            steps.advance("稼働記録を照会できました。")
            if summary.get("workers"):
                steps.advance("15分以内の応答があります。")
        return *ocr_state(enabled, summary), None
    steps.begin("稼働記録", "ワーカーの応答", "版の照合", "処理状況")
    if role == "ingest":
        s = worker_status.snapshot()
        steps.advance("稼働記録を照会できました。")
        if s.get("worker_alive"):
            steps.advance("稼働中のワーカーがあります。")
        if s["message"]:
            return "ng", s["message"], None
        steps.advance("Web アプリと同じ版です。")
        state = {"idle": "待機中", "running": "実行中", "waiting_version": "版の一致待ち"}.get(s["worker_state"], "応答あり")
        return "ok", f'{state}・受付待ち {s["queued"]} 件・版 {s["worker_version"]}', None
    live = [w for w in workers.list_live("answer") if w["state"] != "stopping"]
    steps.advance("稼働記録を照会できました。")
    if live:
        steps.advance("稼働中のワーカーがあります。")
    if not any(w["app_version"] == app_version.current() for w in live):
        return "ng", "版が一致しません" if live else "応答なし", None
    steps.advance("Web アプリと同じ版です。")
    n = len(chat_runs.list_running())
    return "ok", f"回答中 {n} 件" if n else "待機中", n


def worker_check(role: str) -> dict:
    start = time.monotonic()
    row = {"id": role, "label": WORKERS[role]}
    with steps.capture(row):
        try:
            status, reason, active = _worker(role)
        except (psycopg.Error, OSError, ValueError, RuntimeError, KeyError, TypeError):
            status, reason, active = "incomplete", "稼働記録を取得できません", None
        row.update(status=status, reason=reason, active=active, elapsed_ms=int((time.monotonic() - start) * 1000))
    return row


def _kb(path: Path) -> dict:
    try:
        return {k.rstrip(":"): int(v) * 1024 for k, v, *unit in
                (x.split() for x in path.read_text().splitlines() if x.endswith(" kB"))}
    except (OSError, ValueError):
        return {}


def _sample(proc: Path):
    try:
        fields = [int(x) for x in (proc / "stat").read_text().splitlines()[0].split()[1:9]]
        total, idle = sum(fields), fields[3] + fields[4]
    except (ValueError, OSError, IndexError):
        return None, None, {}
    processes = {}
    for path in proc.glob("[0-9]*/stat"):
        try:
            fields = path.read_bytes().rsplit(b") ", 1)[1].split()
            processes[int(path.parent.name)] = (int(fields[1]), int(fields[19]), int(fields[11]) + int(fields[12]))
        except (ValueError, OSError, IndexError):
            continue
    return total, idle, processes


def _roots(proc: Path, run: Path) -> dict:
    roots = {os.getpid(): "Web"}
    for role, (name, marker) in _PID_FILES.items():
        try:
            pid = int((run / (name + ".pid")).read_text())
            if marker in (proc / str(pid) / "cmdline").read_bytes():
                roots[pid] = WORKERS.get(role, "MCP")
        except (OSError, ValueError):
            continue
    return roots


def _process_rows(proc, roots, before, after, delta):
    rows = []
    for pid, (parent, start, ticks) in after.items():
        ancestor, seen = pid, set()
        while ancestor not in roots and ancestor in after and ancestor not in seen:
            seen.add(ancestor)
            ancestor = after[ancestor][0]
        if ancestor not in roots:
            continue
        stats = _kb(proc / str(pid) / "status")
        prev = before.get(pid)
        cpu = round(100 * (ticks - prev[2]) / delta, 2) if delta and prev and prev[1] == start else None
        rows.append({"pid": pid, "label": roots[ancestor] + ("" if pid == ancestor else "（子）"), "cpu_pct": cpu,
                     "memory_used": stats.get("VmRSS"), "swap_used": stats.get("VmSwap")})
    return rows


def _swap_io(proc: Path) -> dict:
    global _previous_swap
    with _swap_lock:
        try:
            data = dict(x.split() for x in (proc / "vmstat").read_text().splitlines())
            now = (time.monotonic(), int(data["pswpin"]), int(data["pswpout"]))
            page = os.sysconf("SC_PAGE_SIZE")
        except (KeyError, OSError, ValueError):
            return {}
        old, _previous_swap = _previous_swap, now
        if not old or min(now[1] - old[1], now[2] - old[2]) < 0:
            return {}
        return {"seconds": round(now[0] - old[0], 1), "read": (now[1] - old[1]) * page,
                "write": (now[2] - old[2]) * page}


def measure(proc: Path, run: Path) -> dict:
    total, idle, before = _sample(proc)
    if total is not None:
        time.sleep(0.25)
    current, waiting, after = _sample(proc)
    delta = current - total if total is not None and current and current > total else None
    server = {"cpu_pct": round(100 * (1 - (waiting - idle) / delta), 2) if delta else None,
              "swap_io": _swap_io(proc)}
    mem = _kb(proc / "meminfo")
    for name, full, free in (("memory", "MemTotal", "MemAvailable"), ("swap", "SwapTotal", "SwapFree")):
        server[name + "_total"] = mem.get(full)
        server[name + "_used"] = mem[full] - mem[free] if full in mem and free in mem else None
    try:
        disk = shutil.disk_usage(run)
        server.update(disk_total=disk.total, disk_used=disk.used)
    except OSError:
        server.update(disk_total=None, disk_used=None)
    rows = _process_rows(proc, _roots(proc, run), before, after, delta)
    app = {}
    for field in ("cpu_pct", "memory_used", "swap_used"):
        values = [r[field] for r in rows if r[field] is not None]
        app[field] = round(sum(values), 2) if values else None
    return {"at": datetime.now(UTC).isoformat(), "server": server, "processes": rows, "app": app}


def snapshot():
    return {**measure(Path("/proc"), log_setup.run_dir()), "workers": [worker_check(k) for k in WORKERS]}


_disk_lock = threading.Lock()


class Measuring(Exception):
    pass


def disk_targets() -> dict[str, Path]:
    return {"解析結果": worlds.derived_dir("sample").parent,
            "OCR 観測記録": worlds.observation_base_dir(), "ログ・稼働記録": log_setup.run_dir()}


def ensure_disk_idle() -> None:
    if any(w["state"] == "running" for w in worker_status.live_workers()):
        raise Measuring("取り込みが終わってから計測してください")


def measure_disk_target(path: Path, cancelled: Callable[[], bool]) -> int | None:
    """1区分の合計を返す。中止・読取失敗時は途中の容量を返さない。"""
    try:
        if path.is_symlink() or not path.is_dir():
            return None
        size = 0
        stack = [path]
        while stack:
            if cancelled():
                return None
            with os.scandir(stack.pop()) as items:
                for item in items:
                    if cancelled():
                        return None
                    if item.is_dir(follow_symlinks=False):
                        stack.append(item.path)
                    elif item.is_file(follow_symlinks=False):
                        size += item.stat(follow_symlinks=False).st_size
        return size
    except OSError:
        return None


def disk_usage():
    if not _disk_lock.acquire(blocking=False):
        raise Measuring("別の計測が進行中です")
    try:
        ensure_disk_idle()
        items = [{"label": label, "bytes": measure_disk_target(root, lambda: False)}
                 for label, root in disk_targets().items()]
        return {"items": items, "at": datetime.now(UTC).isoformat()}
    finally:
        _disk_lock.release()
