"""変換の方式（`legacy_backend`）と、別ホストのワーカーへの原本の渡し方（`office_transfer_mode`）を、全体設定 → 環境変数 → 既定の順に選ぶ。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import os

from . import base


# 選択可能なバックエンド（検証と UI 選択肢に使う）。"none"＝未対応表示（既定）、"libreoffice"＝WSL 内の soffice で変換、"office_com"＝Windows 側の本物の Office（忠実変換）。
KNOWN_BACKENDS: frozenset[str] = frozenset({"none", "libreoffice", "office_com"})
# UI の選択肢表示順（既定の「使わない」を先頭に・KNOWN_BACKENDS と集合として一致）。
BACKEND_OPTIONS: tuple[str, ...] = ("none", "libreoffice", "office_com")
_DEFAULT_BACKEND = "none"

_warned_unknown_backend: set[str] = set()


def _system_setting(key: str) -> str | None:
    """全体設定 system_settings の `key`（非空 str のみ）。読めない/未設定は None（env へ倒す）。store を読めない文脈（MCP サブプロセス・DB 停止中）は例外を握って None。"""
    try:
        from sherpa import store
        val = store.get_system_settings().get(key)
    except Exception:
        return None
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _normalize_choice(name: str, known: frozenset[str], default: str, warned: set[str], warning: str) -> str:
    """`known` に無い名前は `default` に倒す（名前ごとにプロセス内で1回だけ `warning` を出す）。"""
    if name in known:
        return name
    if name not in warned:
        warned.add(name)
        base._log.warning(warning, name, ",".join(sorted(known)))
    return default


# バックエンド解決（system_settings > env > 既定）

def _env_backend() -> str:
    """MCP スナップショット env `SHERPA_MCP_LEGACY_BACKEND`（未設定は既定 "none"）。正規化のみ（既知/未知の判定は `_normalize`）。MCP サブプロセスには `_mcp_env` が親の実効値をここへスナップショットする。"""
    return (os.environ.get("SHERPA_MCP_LEGACY_BACKEND") or _DEFAULT_BACKEND).strip() or _DEFAULT_BACKEND


def _normalize(name: str) -> str:
    """未知のバックエンド名は "none" に倒す（プロセス内で1回だけ警告）。"""
    return _normalize_choice(name, KNOWN_BACKENDS, _DEFAULT_BACKEND, _warned_unknown_backend,
                             "未知の legacy_backend を無視します: %s（既知: %s）")


def legacy_backend_name() -> str:
    """実効バックエンド名（system_settings > MCP スナップショット > 既定）。既知の none|libreoffice|office_com のみ（未知は none）。"""
    sysv = _system_setting("legacy_backend")
    return _normalize(sysv if sysv is not None else _env_backend())


def env_default_backend() -> str:
    """system_settings を無視した既定の実効バックエンド（設定画面の「未設定に戻すと何になるか」表示用）。"""
    return _normalize(_env_backend())


# transfer_mode 解決（office_com の http モード限定・system_settings > env > 既定）

# 別ホストのワーカーへ原本をどう渡すか。"path"（既定）｜"upload"（ファイル本体を毎回送る）｜"auto"（path→失敗時 upload へ縮退）。direct モードには適用しない。
KNOWN_TRANSFER_MODES: frozenset[str] = frozenset({"path", "upload", "auto"})
TRANSFER_MODE_OPTIONS: tuple[str, ...] = ("path", "upload", "auto")
_DEFAULT_TRANSFER_MODE = "path"
_warned_unknown_transfer_mode: set[str] = set()


def _env_transfer_mode() -> str:
    """env `SHERPA_OFFICE_TRANSFER_MODE`（未設定は既定 "path"）。"""
    return (os.environ.get("SHERPA_OFFICE_TRANSFER_MODE") or _DEFAULT_TRANSFER_MODE).strip() or _DEFAULT_TRANSFER_MODE


def _normalize_transfer_mode(name: str) -> str:
    """未知の transfer_mode は "path" に倒す（プロセス内で1回だけ警告）。"""
    return _normalize_choice(name, KNOWN_TRANSFER_MODES, _DEFAULT_TRANSFER_MODE, _warned_unknown_transfer_mode,
                             "未知の office_transfer_mode を無視します: %s（既知: %s）")


def transfer_mode_name() -> str:
    """実効 transfer_mode（system_settings > env > 既定 "path"）。office_com の http モードでのみ意味を持つ。"""
    sysv = _system_setting("office_transfer_mode")
    return _normalize_transfer_mode(sysv if sysv is not None else _env_transfer_mode())


def env_default_transfer_mode() -> str:
    """system_settings を無視した env/既定の実効 transfer_mode（設定画面の「未設定に戻すと何になるか」表示用）。"""
    return _normalize_transfer_mode(_env_transfer_mode())
