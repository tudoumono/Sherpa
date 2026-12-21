"""ログの保存期間・合計容量と、管理者向けの点検結果。"""
from __future__ import annotations

import datetime as dt
import fcntl
import gzip
import os
import re
import shutil
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

from . import log_files as files
from .log_settings import DEFAULTS, effective


def inventory(root: Path) -> dict:
    if not files.safe_dir(root):
        raise OSError("ログの置き場にリンクは使えません")
    if not root.exists():
        return {}
    records = {}
    for path in root.iterdir():
        if files.family(path):
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            if files.regular(st):
                records[path] = st
    return records


def plan(records: dict, policy: dict, now: float) -> dict:
    """削除の順序と理由を返す。現行ファイルは容量に含め、削除しない。"""
    days = {"errors.log": policy["log_error_retention_days"], "usage.log": policy["log_usage_retention_days"]}
    total = sum(info.st_size for info in records.values())
    candidates = {}
    archives = sorted((p for p in records if p.name not in files.MANAGED and files.family(p)),
                      key=lambda p: (records[p].st_mtime, files.archive_order(p)))
    for path in archives:
        ttl = days.get(files.family(path), policy["log_retention_days"])
        if now - records[path].st_mtime >= ttl * 86400:
            candidates[path] = "期限"
            total -= records[path].st_size
    for path in archives:
        if total <= policy["log_total_mb"] * files.MIB:
            break
        if path not in candidates:
            candidates[path] = "容量"
            total -= records[path].st_size
    return candidates


def _unchanged(path: Path, old) -> bool:
    cur = files.checked(path)
    return os.path.samestat(old, cur) and (cur.st_size, cur.st_mtime_ns) == (old.st_size, old.st_mtime_ns)


def _clear_interrupted(root: Path) -> None:
    """中断した圧縮の一時ファイルだけを回収する。実行中の圧縮はロックで保護する。"""
    with files.locked(root):
        for path in root.glob(".*.log.compress-*"):
            m = re.fullmatch(r"\.(.+\.log)\.compress-[a-z0-9_]{8}", path.name)
            if not m:
                continue
            source = root / m[1]
            if not files.family(source) or source.name in files.MANAGED or not source.exists():
                continue
            try:
                files.checked(source)
                info = files.checked(path)
                with path.open("rb") as fp:
                    fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if _unchanged(path, info):
                        path.unlink()
            except BlockingIOError:
                continue
            except OSError:
                files.notice(root, "delete")


def _recover_duplicate(path, info, target):
    """圧縮後に原本が残った場合、両方の内容と同一性を確かめてから原本だけを外す。"""
    compressed = files.checked(target)
    with path.open("rb") as src, gzip.open(target, "rb") as gz:
        while chunk := src.read(256 * 1024):
            if gz.read(len(chunk)) != chunk:
                raise OSError
        if gz.read(1):
            raise OSError
    with files.locked(path.parent):
        if not _unchanged(path, info) or not _unchanged(target, compressed):
            raise OSError
        path.unlink()


def _compress(path: Path, info) -> None:
    """書き手を止めずに圧縮し、完成したファイルだけを公開する。"""
    target = path.with_suffix(".log.gz")
    if os.path.lexists(target):
        _recover_duplicate(path, info, target)
        return
    with files.locked(path.parent):
        out = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.compress-", delete=False)
        fcntl.flock(out, fcntl.LOCK_EX)
    with out:
        tmp = Path(out.name)
        try:
            with path.open("rb") as src, gzip.GzipFile(filename="", mode="wb", fileobj=out, compresslevel=3) as gz:
                if not os.path.samestat(os.fstat(src.fileno()), info):
                    raise OSError
                shutil.copyfileobj(src, gz, length=256 * 1024)
            out.flush()
            os.fsync(out.fileno())
            os.utime(tmp, ns=(info.st_atime_ns, info.st_mtime_ns))
            with files.locked(path.parent):
                if not _unchanged(path, info) or os.path.lexists(target):
                    raise OSError
                tmp.rename(target)
                path.unlink()
        finally:
            tmp.unlink(missing_ok=True)


def _rotate_current(root, policy):
    with files.locked(root):
        records = inventory(root)
        current = sorted((p for p in records if p.name in files.MANAGED), key=lambda p: records[p].st_mtime)
        active = sum(records[p].st_size for p in current)
        for path in current:
            if not records[path].st_size:
                continue
            try:
                force = active > policy["log_total_mb"] * files.MIB
                files.split(path, policy["log_max_mb"] * files.MIB, force=force)
                if not path.exists():
                    active -= records[path].st_size
                    with files.open_append(path):
                        pass
            except OSError:
                files.notice(root, "rotate")


def _prune(root: Path, policy: dict, now: float, attempted=None) -> None:
    with files.locked(root):
        records = inventory(root)
        # 未圧縮の新着と照合できなかった組は、他のログの容量判定に含めない。
        pending = set()
        for path in records:
            if path.name in files.MANAGED or path.suffix == ".gz":
                continue
            target = path.with_suffix(".log.gz")
            if target in records:
                pending.update((path, target))
            elif attempted is not None and path not in attempted:
                pending.add(path)
        settled = {p: st for p, st in records.items() if p not in pending}
        for path, reason in plan(settled, policy, now).items():
            try:
                if _unchanged(path, records[path]):
                    path.unlink()
                    if reason == "容量":
                        files.notice(root, "early")
            except OSError:
                files.notice(root, "delete")


@contextmanager
def _saved_policy():
    """設定の更新と削除を同じロックで直列化する。圧縮中はロックしない。"""
    from .store import settings as store_settings
    from .store.db import _connect

    with _connect(connect_timeout=3) as conn:
        conn.execute("SET LOCAL statement_timeout = 3000")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (store_settings._ENV_SEED_LOCK,))
        rows = conn.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (list(DEFAULTS),))
        yield effective({row["key"]: row["value"] for row in rows})


def maintain(root: Path, settings: dict, stop=None, *, verify=_saved_policy) -> None:
    policy = effective(settings)
    files.publish(root, policy)
    _clear_interrupted(root)
    _rotate_current(root, policy)
    records = inventory(root)
    now = time.time()
    expired = plan(records, policy, now)
    for path, info in records.items():
        if stop is not None and stop.is_set():
            return
        if path.name in files.MANAGED or path.suffix == ".gz":
            continue
        if expired.get(path) == "期限" and path.with_suffix(".log.gz") not in records:
            continue
        try:
            _compress(path, info)
        except (OSError, EOFError, zlib.error):
            files.notice(root, "compress")
    if not plan(inventory(root), policy, now):
        return
    with verify() as current:
        if current == policy and (stop is None or not stop.is_set()):
            _prune(root, policy, now, records)


def start(root: Path, stop: threading.Event) -> threading.Thread:
    from .store import settings as store_settings

    def run():
        while not stop.is_set():
            try:
                settings = store_settings._read_system_settings_fresh(connect_timeout=3, statement_timeout_ms=3000)
            except Exception:  # noqa: BLE001  DB 不達時は削除しない
                files.notice(root, "settings")
            else:
                try:
                    maintain(root, settings, stop)
                except Exception:  # noqa: BLE001  次の点検を止めない
                    files.notice(root, "scan")
            stop.wait(30)

    worker = threading.Thread(target=run, name="log-maintenance", daemon=True)
    worker.start()
    return worker


def _iso(timestamp):
    return dt.datetime.fromtimestamp(timestamp, dt.UTC).isoformat() if timestamp is not None else None


def _event(root, kind):
    try:
        return files.checked(root / (".log-event-" + kind)).st_mtime
    except OSError:
        return None


def _rotation(path):
    try:
        return dt.datetime.strptime(files.archive_order(path)[0], "%Y%m%d-%H%M%S").timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def status(root: Path, settings: dict) -> dict:
    """管理対象の種類ごとに容量と時刻だけを返す。"""
    records = inventory(root)
    rows = []
    for name in sorted(files.MANAGED):
        paths = [p for p in records if files.family(p) == name and records[p].st_size]
        last = [_rotation(p) for p in paths if p.name != name]
        oldest = min((records[p].st_mtime for p in paths), default=None)
        rows.append({"name": name, "bytes": sum(records[p].st_size for p in paths), "oldest": _iso(oldest),
                     "last_rotation": _iso(max((t for t in last if t is not None), default=None))})
    total = sum(r["bytes"] for r in rows)
    errors = [(_event(root, kind), message) for kind, message in files.FAILURES.items()]
    at, message = max((pair for pair in errors if pair[0] is not None), default=(None, None))
    return {"files": rows, "total_bytes": total, "last_error": message, "last_error_at": _iso(at),
            "early_deletion_at": _iso(_event(root, "early")),
            "over_limit": total > effective(settings)["log_total_mb"] * files.MIB}
