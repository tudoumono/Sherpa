"""稼働中のログの追記と退避。書き手は行ごとに同じディレクトリをロックする。"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .log_settings import DEFAULTS, effective

MIB = 1024 * 1024
SUBSYSTEMS = {
    "libreoffice": ("sherpa.convert.libreoffice", "libreoffice.log"),
    "convert": ("sherpa.ingest.convert", "convert.log"),
    "embed": ("sherpa.embed", "embed.log"),
    "usage": ("sherpa.usage", "usage.log"),
    "codex": ("sherpa.codex", "codex.log"),
}
STREAMS = {"api.log", "ingest-worker.log", "answer-worker.log", "mcp.log", "caddy.log"}
MANAGED = STREAMS | {name for _, name in SUBSYSTEMS.values()} | {"errors.log"}
_ARCHIVE = re.compile(r"([a-z-]+)-([0-9]{8}-[0-9]{6})(?:-([0-9]{1,9}))?\.log(?:\.gz)?")
_POLICY = ".log-settings.json"
FAILURES = {
    "write": "ログの書き込みに失敗しました",
    "rotate": "ログの分割に失敗しました",
    "compress": "退避ログの圧縮に失敗しました",
    "delete": "退避ログの削除に失敗しました",
    "settings": "ログ設定を取得・反映できませんでした",
    "scan": "ログの点検に失敗しました",
}
_last_warning = {}
_local = threading.local()


def family(path: Path) -> str | None:
    if path.name in MANAGED:
        return path.name
    match = _ARCHIVE.fullmatch(path.name)
    if match and (name := match[1] + ".log") in MANAGED:
        return name
    return None


def archive_order(path: Path):
    match = _ARCHIVE.fullmatch(path.name)
    return (match[2], int(match[3] or 1), path.name)


def safe_dir(directory: Path) -> bool:
    return all(p.name != ".." and not p.is_symlink() for p in (*directory.parents, directory))


def regular(st) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def checked(path: Path):
    st = path.lstat()
    if not regular(st):
        raise OSError("ログにリンクや特殊ファイルは使えません")
    return st


@contextmanager
def locked(directory: Path):
    if not safe_dir(directory):
        raise OSError("ログの置き場にリンクは使えません")
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _local.pending = set()
        yield
    finally:
        os.close(fd)
        pending = getattr(_local, "pending", None)
        _local.pending = None
        for kind in pending or ():
            _warn(kind)


def open_append(path: Path):
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not regular(os.fstat(fd)):
        os.close(fd)
        raise OSError("ログにリンクや特殊ファイルは使えません")
    return os.fdopen(fd, "ab")


def _warn(kind: str) -> None:
    if kind in FAILURES and time.monotonic() - _last_warning.get(kind, -60) >= 60:
        _last_warning[kind] = time.monotonic()
        try:
            print(FAILURES[kind], file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass


def notice(directory: Path, kind: str) -> None:
    """本文・例外・パスを残さず、各事象の最終発生日時だけを記録する。"""
    if getattr(_local, "pending", None) is not None:
        _local.pending.add(kind)
    else:
        _warn(kind)
    try:
        if safe_dir(directory):
            with open_append(directory / (".log-event-" + kind)) as fp:
                os.utime(fp.fileno())
    except OSError:
        pass


def read_policy(directory: Path) -> dict:
    """分割サイズの共有用。削除には必ずDBから取得した設定を使う。"""
    path = directory / _POLICY
    if not safe_dir(directory):
        return DEFAULTS.copy()
    try:
        if checked(path).st_size > 1024:
            raise ValueError
        with path.open("rb") as fp:
            data = json.loads(fp.read(1025))
        if not isinstance(data, dict):
            raise TypeError
        return effective(data)
    except FileNotFoundError:
        return DEFAULTS.copy()
    except (OSError, ValueError, TypeError):
        notice(directory, "settings")
        return DEFAULTS.copy()


def publish(directory: Path, policy: dict) -> None:
    """ログ管理の整数値のみを他プロセスに渡す。"""
    path = directory / _POLICY
    _local.limit = None
    with locked(directory):
        if path.exists() and regular(path.lstat()) and read_policy(directory) == policy:
            return
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as fp:
            tmp = Path(fp.name)
            try:
                fp.write(json.dumps(effective(policy)).encode())
                fp.flush()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)


def _archive(path: Path) -> None:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = f"{path.stem}-{ts}"
    candidate = path.with_name(prefix + ".log")
    n = 1
    while os.path.lexists(candidate) or os.path.lexists(str(candidate) + ".gz"):
        n += 1
        candidate = path.with_name(f"{prefix}-{n}.log")
    path.rename(candidate)


def split(path: Path, limit: int, incoming: int = 0, *, force=False) -> None:
    try:
        st = checked(path)
    except FileNotFoundError:
        return
    if not st.st_size:
        return
    if force or st.st_size + incoming > limit or dt.date.fromtimestamp(st.st_mtime) < dt.date.today():
        _archive(path)


def _limit(directory):
    now = time.monotonic()
    cached = getattr(_local, "limit", None)
    if cached and cached[0] == directory and now < cached[1]:
        return cached[2]
    limit = read_policy(directory)["log_max_mb"] * MIB
    _local.limit = (directory, now + 1, limit)
    return limit


def append(path: Path, data: bytes) -> None:
    """1件の途中では分割しない。退避失敗時も元のファイルへの追記を試す。"""
    if path.name not in MANAGED:
        raise OSError("管理対象外のログです")
    directory = path.parent
    try:
        with locked(directory):
            try:
                split(path, _limit(directory), len(data))
            except OSError:
                notice(directory, "rotate")
            with open_append(path) as fp:
                fp.write(data)
    except OSError:
        notice(directory, "write")
        raise
