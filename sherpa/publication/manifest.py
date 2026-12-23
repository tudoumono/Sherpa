"""公開確認に使う原本・設定の照合。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import PurePosixPath

from sherpa import path_rules, safe_open
from sherpa.ingest import source_scan

from . import progress


def _error(code, text):
    from fastapi import HTTPException
    return HTTPException(code, text)


def digest(value):
    result = hashlib.sha256()
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        result.update(chunk.encode())
    return result.hexdigest()


def reading_conditions(world, root, rules=None):
    st = root.stat()
    return digest([str(root.resolve()), st.st_dev, st.st_ino, path_rules.snapshot_env(world, rules)])


def source_signature(previous, resolve):
    """対象のファイル明細と解析設定から署名を作る。"""
    old = sorted((name, *values[:3]) for name, values in previous.items())
    return None if any(None in item for item in old) else source_scan._sig(old, resolve)


def matches_settings(previous, resolve, expected):
    return bool(expected) and source_signature(previous, resolve) == expected


def _hash(root, rel, expected):
    fd = safe_open.open_file_nofollow_walk(root, PurePosixPath(rel).parts)
    with os.fdopen(fd, "rb") as stream:
        result = hashlib.file_digest(stream, "sha256").hexdigest()
        stat = os.fstat(stream.fileno())
        if expected != [stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]:
            raise _error(409, "走査中に原本が変わりました。もう一度確認してください。")
    return result


def scan(world, cached=None, *, hash_only=None):
    """全体の変更検出用の署名と明細を返す。再照合では公開済みパスだけ本文を読む。"""
    snapshot = source_scan.world_state(world, progress=progress.counter("原本の一覧を確認中"))
    sig, files = snapshot
    if not sig or files is None or not snapshot.scan.walk.complete or any(
            None in item for item in files.values()):
        raise _error(409, "原本を確認できません。読み取り権限と接続を確認してください。")
    root = snapshot.scan.walk.root
    try:
        progress.report("原本を確認中", 0, len(files))
        for n, (rel, value) in enumerate(files.items(), 1):
            if hash_only is not None and rel not in hash_only:
                continue
            previous = cached.get(rel) if cached else None
            if previous and len(previous) == 4 and previous[:3] == value:
                value.append(previous[3])
            else:
                value.append(_hash(root, rel, value))
            if not previous or n % 500 == 0 or n == len(files):
                progress.report("原本を確認中", n, len(files))
        access = reading_conditions(world, root)
    except OSError as exc:
        raise _error(409, "原本の読み取りに失敗しました。") from exc
    return sig, files, access


def content_changes(previous, current):
    """公開時のパス単位でサイズと内容を比較する。日時の差は無視する。"""
    added = len(current.keys() - previous.keys())
    removed = len(previous.keys() - current.keys())
    changed = sum(current[k][2:] != previous[k][2:] for k in current.keys() & previous.keys())
    return added, removed, changed


def changes(previous, current):
    before = previous or {}
    added, modified, deleted = [], [], []
    for name, value in current.items():
        if name not in before:
            added.append(name)
        elif before[name] != value[:len(before[name])]:
            modified.append(name)
    for name in before:
        if name not in current:
            deleted.append(name)
    return {"added": added, "modified": modified, "deleted": deleted}


def major(previous, current):
    if not previous:
        return False
    removed = sum(name not in current for name in previous)
    return removed >= 100 and removed * 10 >= len(previous)
