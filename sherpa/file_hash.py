"""ファイルの内容の SHA-256（依存を持たない末端モジュール）。"""
from __future__ import annotations

import hashlib
from pathlib import Path


def sha256_hex(path: Path) -> str:
    """ファイルを 1 MiB ずつ読んで、内容の SHA-256 を 16 進で返す。"""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()
