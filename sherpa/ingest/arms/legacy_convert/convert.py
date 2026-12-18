"""旧形式の変換の入口。今の環境で変換できる拡張子・構成署名の値・方式ごとの振り分けを持つ。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import os
from pathlib import Path

from . import libreoffice, office_convert, office_probe, settings, soffice


# 旧バイナリ → 新形式（OOXML）拡張子の対応。
LEGACY_EXT_MAP: dict[str, str] = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}


# 変換可否・構成署名

def legacy_exts() -> set[str]:
    """今この環境で旧→新変換できる拡張子集合（.doc/.xls/.ppt）。バックエンド none／バックエンド不達は空集合。

    env `SHERPA_LEGACY_EXTS` が設定されていれば最優先でそれを信じ、soffice 検出／office_com healthz は一切実行しない。MCP サブプロセス（`agents._mcp_env`）が親の実効値スナップショットをこの env に積んで渡す入口で、MCP には office_com の URL/TOKEN を渡さない（シークレットを露出させない）。カンマ区切り（例 ".doc,.xls,.ppt"）・空文字列は「対象なし」。
    呼び出し側（`derived.arms_state.convertible_exts`）は ooxml アーム有効時のみこの集合を採用する（ここではバックエンド到達性のみ判定する）。
    """
    if "SHERPA_LEGACY_EXTS" in os.environ:
        raw = os.environ["SHERPA_LEGACY_EXTS"]
        return {e.strip() for e in raw.split(",") if e.strip()}
    backend = settings.legacy_backend_name()
    if backend == "none":
        return set()
    if backend == "libreoffice" and not soffice.soffice_available():
        return set()
    if backend == "office_com":
        return office_probe.office_com_available_exts()  # アプリ単位でゲート（healthz probe はここでのみ実行）
    return set(LEGACY_EXT_MAP)


def legacy_sig_value() -> str:
    """アーム構成署名（`derived.arms_state._arms_sig`）に載せる実効バックエンド値。変換が実際に可能な時だけ backend 名。

    バックエンドを選んでも変換手段が無ければ "none"（soffice 未検出・ワーカー不達・対応アプリ無し）。soffice/ワーカーの後付け導入、バックエンド切替、office_com の利用可能アプリ集合の変化で署名が変わる。soffice/Office のバージョンは署名に含めない（provenance には残す）。office_com は `"office_com:<ソート済みアプリ名カンマ区切り>"`（例 `office_com:excel,word`）。
    """
    backend = settings.legacy_backend_name()
    if backend == "libreoffice" and soffice.soffice_available():
        return "libreoffice"
    if backend == "office_com":
        apps = office_probe._office_com_available_apps()
        if apps:
            return "office_com:" + ",".join(sorted(apps))
        return "none"
    return "none"


# 変換本体

def convert_to_ooxml(src: Path, target_ext: str) -> bytes | None:
    """旧形式 `src` を新形式（`target_ext`＝.docx/.xlsx/.pptx）へ変換したバイト列。変換不可/失敗は None。

    バックエンド＝libreoffice（WSL 内 soffice）｜office_com（direct＝ps1 one-shot・既定／http＝Windows 側ワーカー・`transfer_mode` で path/upload/auto）。office_com のモードは `office_com_mode()`（unavailable なら None）。例外は握って None。
    """
    backend = settings.legacy_backend_name()
    if backend == "libreoffice":
        return libreoffice._convert_libreoffice(Path(src), target_ext)
    if backend == "office_com":
        mode = office_probe.office_com_mode()
        if mode == "http":
            return office_convert._convert_office_com_via_transfer_mode(Path(src), target_ext)
        if mode == "direct":
            return office_convert._convert_office_com_direct(Path(src), target_ext)
        return None  # unavailable（URL 未設定かつ powershell 未検出）
    return None  # none は変換しない
