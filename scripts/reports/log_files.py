"""運用ログの世代を列挙し、通常ファイルと圧縮ファイルを行単位で読む。"""
from __future__ import annotations

import gzip
import io
import json
import os
import re
import stat
import zlib
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

_NAMES = frozenset({
    "api", "answer-worker", "ingest-worker", "mcp", "caddy", "convert",
    "libreoffice", "embed", "codex", "usage", "errors",
})
_ARCHIVE = re.compile(
    r"(?P<name>.+)-(?P<stamp>[0-9]{8}-[0-9]{6})(?:-(?P<num>[0-9]{1,10}))?\.log(?:\.gz)?")
_MAX_LINE = 256 * 1024
READ_ERRORS = (OSError, EOFError, zlib.error, ValueError)


def _safe_file(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except OSError:
        return False


def _generation(path: Path):
    m = _ARCHIVE.fullmatch(path.name)
    if m and m["name"] in _NAMES:
        return m["name"], m["stamp"], int(m["num"] or 1)
    if path.suffix == ".log" and path.stem in _NAMES:
        return path.stem, "", 0
    return None


def _files(log_dir: Path):
    if any(p.is_symlink() or p.name == ".." for p in (*log_dir.parents, log_dir)):
        return
    for path in log_dir.glob("*.log*"):
        key = _generation(path)
        if key and _safe_file(path):
            yield key, path


def default_names(log_dir: Path) -> list[str]:
    return sorted({key[0] for key, _ in _files(log_dir)})


def list_generations(log_dir: Path, name: str, include_rotated: bool) -> list[Path]:
    """古い世代から同秒の連番順に並べ、現行を最後にする。圧縮途中は元ファイルを一度だけ読む。"""
    paths = {}
    for (family, stamp, num), path in _files(log_dir):
        if (family == name and (include_rotated or not stamp)) or path.name == f"{name}.log":
            key = (not stamp, stamp, num)
            if key not in paths or path.suffix == ".log":
                paths[key] = path
    return [paths[key] for key in sorted(paths)]


def has_rotated_generations(log_dir: Path, name: str) -> bool:
    return any(family == name and stamp for (family, stamp, _), _ in _files(log_dir))


def read_lines(path: Path):
    """リンク・特殊ファイルは開かない。巨大な行は途中で切らず、そのファイルの回収を中止する。"""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as raw:
        info = os.fstat(raw.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("log")
        source = gzip.GzipFile(fileobj=raw) if path.suffix == ".gz" else raw
        with io.TextIOWrapper(source, encoding="utf-8", errors="replace") as stream:
            while line := stream.readline(_MAX_LINE + 1):
                if len(line) > _MAX_LINE:
                    raise ValueError("line")
                yield line


def _recent_paths(log_dir: Path, days: int):
    cutoff = datetime.now() - timedelta(days=days)
    paths = []
    for name in default_names(log_dir):
        last = datetime.min
        for path in list_generations(log_dir, name, include_rotated=True):
            _, stamp, num = _generation(path)
            try:
                if stamp:
                    ts = datetime.strptime(stamp, "%Y%m%d-%H%M%S")
                    if ts < cutoff:
                        continue
                else:
                    ts = datetime.fromtimestamp(path.stat().st_mtime)
            except (ValueError, OSError, OverflowError):
                continue
            if not stamp and ts <= last:
                ts, num = last, 10**11
            last = ts
            paths.append((ts, num, path))
    return [path for _, _, path in sorted(paths, reverse=True)]


def protect_prefix(masker, header):
    # 前の世代が期限切れでも、先頭に残った鍵や資料名の続きは回収しない。
    started = False

    def clean(line):
        nonlocal started
        if not started:
            started = bool(header.match(line) or line.startswith('{"level":'))
            if not started:
                return "[REDACTED]"
        return masker(line)

    return clean


def _masked_tail(path: Path, budget: int, redact):
    """鍵ブロック・継続行の伏せ字は先頭から順に行い、予算に収まる行を末尾から残す。"""
    tail = bytearray()
    omitted = 0
    for line in read_lines(path):
        masked = redact(line)
        if line.endswith("\n") and not masked.endswith("\n"):
            masked += "\n"
        tail.extend(masked.encode("utf-8"))
        overflow = len(tail) - budget
        if overflow > 0:
            end = tail.find(b"\n", overflow - 1)
            cut = end + 1 if end >= 0 else len(tail)
            omitted += cut
            del tail[:cut]
    return tail, omitted


def collect_logs(log_dir: Path, days: int, max_mb: float, new_redactor) -> list:
    """種類ごとに世代をまたいで伏せ字処理し、新しい行を優先して容量内に収める。"""
    limit = max(0, int(max_mb * 1024 * 1024))
    queue = deque()
    used = 0
    out, skipped, partial, in_key = [], [], {}, {}
    for path in reversed(_recent_paths(log_dir, days)):
        name = path.name.removesuffix(".gz")
        family = _generation(path)[0]
        redact = new_redactor(in_key.get(family, False))
        try:
            data, omitted = _masked_tail(path, limit, redact)
            in_key[family] = redact.in_key_block
        except READ_ERRORS as exc:
            in_key[family] = redact.in_key_block
            error = json.dumps({"error": type(exc).__name__}).encode()
            out.append((f"logs/{name}.error.json", error))
            continue
        if omitted:
            partial[path.name] = omitted
        if not data and omitted:
            skipped.append(path.name)
            partial.pop(path.name)
            continue
        queue.append((path.name, data))
        used += len(data)
        while used > limit:
            oldest, buf = queue[0]
            end = buf.find(b"\n", used - limit - 1)
            if end < 0 or end == len(buf) - 1:
                used -= len(buf)
                queue.popleft()
                skipped.append(oldest)
                partial.pop(oldest, None)
            else:
                partial[oldest] = partial.get(oldest, 0) + end + 1
                del buf[:end + 1]
                used -= end + 1
    while queue:
        name, data = queue.pop()
        out.append(("logs/" + name.removesuffix(".gz"), bytes(data)))
    if skipped or partial:
        summary = {"skipped_files": skipped, "omitted_prefix_bytes": partial, "max_log_mb": max_mb}
        out.append(("logs/truncated.json", json.dumps(summary).encode()))
    return out


def collection_notices(masked_logs: list) -> str:
    """診断用に集めたログの読み取り失敗と容量制限をレポートに載せる。"""
    notices = []
    for path, data in masked_logs:
        if path.endswith(".error.json"):
            notices.append(f"{Path(path).name.removesuffix('.error.json')} は読み取りに失敗しました。\n")
        if path == "logs/truncated.json":
            summary = json.loads(data)
            skipped = len(summary.get("skipped_files") or [])
            partial = len(summary.get("omitted_prefix_bytes") or {})
            if skipped:
                notices.append(f"ログはサイズ上限（--max-log-mb）で打ち切られました（{skipped} 本）。\n")
            if partial:
                notices.append(f"サイズ上限のため {partial} 本は末尾だけを集計しました。\n")
    return "".join(notices)
