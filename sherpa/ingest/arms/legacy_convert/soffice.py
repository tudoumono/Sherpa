"""LibreOffice（soffice）の検出とバージョンの取得。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_VERSION_TIMEOUT_SEC = 15.0  # `soffice --version` のタイムアウト（検出・provenance 用）


# `soffice --version` の結果を bin パス毎にキャッシュ（毎ファイルの provenance でサブプロセスを増やさない）。
_version_cache: dict[str, str | None] = {}


# soffice 検出（env 明示 ＞ PATH）

def _soffice_bin() -> str | None:
    """soffice 実行ファイルの絶対パス。env `SHERPA_SOFFICE_BIN`（絶対パス化＋実行可検査）＞ PATH の soffice。未検出は None（libreoffice バックエンドは実質無効＝変換せず未対応表示）。"""
    override = os.environ.get("SHERPA_SOFFICE_BIN")
    if override:
        try:
            p = Path(override).expanduser().resolve()
        except OSError:
            return None
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None
    return shutil.which("soffice")


def soffice_available() -> bool:
    """soffice が検出できるか（libreoffice バックエンドが実際に使えるかの判定）。"""
    return _soffice_bin() is not None


def soffice_version() -> str | None:
    """`soffice --version` の1行目（bin パス毎にキャッシュ）。未検出/失敗/タイムアウトは None（fail-safe）。"""
    bin_path = _soffice_bin()
    if not bin_path:
        return None
    if bin_path in _version_cache:
        return _version_cache[bin_path]
    version: str | None = None
    try:
        proc = subprocess.run([bin_path, "--version"], capture_output=True, text=True,
                              timeout=_VERSION_TIMEOUT_SEC)
        lines = (proc.stdout or "").strip().splitlines()
        version = lines[0].strip() if lines else None
    except Exception:
        version = None
    _version_cache[bin_path] = version
    return version
