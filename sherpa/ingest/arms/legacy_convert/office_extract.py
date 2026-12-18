"""Office COM での読み取り（PowerPoint の補助構造の抽出・Excel の表示値の補完）。

設計: docs/design/rag.md「アーム一覧」
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from sherpa import file_hash

from . import base, office_convert, office_probe


# Microsoft Excel Range.Text / DisplayFormat.NumberFormat 抽出の対象。変換 backend の選択とは独立した補完で、旧 XLS も原本のまま Excel へ渡す。
_EXCEL_DISPLAY_EXTS: frozenset[str] = frozenset({".xls", ".xlsx"})
_EXCEL_CELL_REF_RE = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_MAX_EXCEL_DISPLAY_CELLS = 50_000
_EXCEL_DISPLAY_SCHEMA = "sherpa-excel-display-v1"


# office_com（http: PowerPoint 補助構造抽出・upload 限定・試作・未配線）

# `deploy/office-com-worker.ps1` の `$script:ExtractStructureExtMap` と対応（PowerPoint 限定）。
_EXTRACT_STRUCTURE_EXTS: frozenset[str] = frozenset({".ppt", ".pptx"})


def extract_structure_office_com_upload(src) -> dict | None:
    """PowerPoint（.ppt/.pptx）をファイル本体ごと multipart 送信し、Windows 側ワーカーの `/extract-structure-upload`（PowerPoint COM による補助構造抽出の試作）から JSON（スライド番号・タイトル・本文テキスト・発表者ノート・非表示フラグ・図形一覧）を取得する。

    `_render_office_com_upload` と同型（http モード・upload 転送限定・原本 sha256 を `source_hash` として添付・直列実行は同じ `_convert_lock`）。取り込みパイプラインへは未配線で、direct モードには未対応。対象外拡張子・URL 未設定・到達不可・失敗・応答 JSON 不正はすべて None。
    """
    src = Path(src)
    if src.suffix.lower() not in _EXTRACT_STRUCTURE_EXTS:
        return None
    url = office_probe._office_com_url()
    if not url:
        return None
    try:
        file_bytes = src.read_bytes()
    except OSError:
        base._log.warning("office_com extract-structure: 原本を読めません: %s", src)
        return None
    source_hash = hashlib.sha256(file_bytes).hexdigest()
    body, ctype = office_convert._build_multipart({"source_hash": source_hash}, "file", src.name, file_bytes)
    with base._convert_lock:
        raw = office_convert._post_multipart(url + "/extract-structure-upload", body, ctype, base._timeout_sec())
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        base._log.warning("office_com extract-structure: 応答 JSON が不正です: %s", src)
        return None
    return data if isinstance(data, dict) else None


# office_com: Microsoft Excel 表示値補完（XLS/XLSX・upload/direct）

def _excel_display_options(targets: dict[str, set[str]]) -> dict | None:
    """sheet/cell 集合を worker へ渡す決定的契約へ正規化する。不正座標や上限超過は None。"""
    cells: list[dict[str, str]] = []
    for sheet in sorted(targets):
        if not isinstance(sheet, str) or not sheet or len(sheet) > 31:
            return None
        for raw_coordinate in sorted(targets[sheet]):
            if not isinstance(raw_coordinate, str):
                return None
            coordinate = raw_coordinate.upper()
            if not _EXCEL_CELL_REF_RE.fullmatch(coordinate):
                return None
            match = re.fullmatch(r"([A-Z]+)([0-9]+)", coordinate)
            assert match is not None
            column = 0
            for char in match.group(1):
                column = column * 26 + ord(char) - ord("A") + 1
            if column > 16_384 or int(match.group(2)) > 1_048_576:
                return None
            cells.append({"sheet": sheet, "cell": coordinate})
            if len(cells) > _MAX_EXCEL_DISPLAY_CELLS:
                return None
    return {"schema": _EXCEL_DISPLAY_SCHEMA, "cells": cells}


def _validated_excel_display_response(
    raw: bytes | None,
    *,
    source_hash: str,
    requested: set[tuple[str, str]],
) -> dict | None:
    """worker 応答を source hash・target 集合・安全 profile まで検証し、不完全な契約を Evidence へ混ぜない。"""
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _EXCEL_DISPLAY_SCHEMA:
        return None
    if data.get("source_hash") != source_hash or data.get("office_app") != "excel":
        return None
    if not isinstance(data.get("worker_version"), str):
        return None
    profile = data.get("worker_profile")
    expected_profile = {
        "read_only": True,
        "macros_disabled": True,
        "update_links": 0,
        "post_open_external_refresh_disabled": True,
        "network_isolation": "deployment_required",
        "calculation": "manual_no_recalculate",
    }
    if not isinstance(profile, dict) or any(profile.get(key) != value for key, value in expected_profile.items()):
        return None
    cells = data.get("cells")
    if not isinstance(cells, list):
        return None
    seen: set[tuple[str, str]] = set()
    normalized: list[dict] = []
    for item in cells:
        if not isinstance(item, dict):
            return None
        sheet, cell = item.get("sheet"), item.get("cell")
        locator = (sheet, cell)
        if not isinstance(sheet, str) or not isinstance(cell, str) or locator not in requested or locator in seen:
            return None
        if not all(isinstance(item.get(key), str) for key in ("text", "number_format", "base_number_format",
                                                               "number_format_local", "number_format_source")):
            return None
        appearance_keys = (
            "base_font_color", "base_fill_color", "display_font_color", "display_fill_color",
        )
        appearance_present = [key in item for key in appearance_keys]
        if any(appearance_present) and not all(appearance_present):
            return None
        if all(appearance_present) and any(
            not isinstance(item[key], int) or isinstance(item[key], bool)
            for key in appearance_keys
        ):
            return None
        seen.add(locator)
        normalized_item = {
            "sheet": sheet,
            "cell": cell,
            "text": item["text"],
            "number_format": item["number_format"],
            "base_number_format": item["base_number_format"],
            "number_format_local": item["number_format_local"],
            "number_format_source": item["number_format_source"],
        }
        if all(appearance_present):
            normalized_item.update({key: item[key] for key in appearance_keys})
        normalized.append(normalized_item)
    missing = data.get("missing", [])
    if not isinstance(missing, list):
        return None
    missing_seen: set[tuple[str, str]] = set()
    normalized_missing: list[dict] = []
    for item in missing:
        if not isinstance(item, dict):
            return None
        sheet, cell, reason = item.get("sheet"), item.get("cell"), item.get("reason")
        locator = (sheet, cell)
        if (not isinstance(sheet, str) or not isinstance(cell, str) or not isinstance(reason, str)
                or locator not in requested or locator in seen or locator in missing_seen):
            return None
        missing_seen.add(locator)
        normalized_missing.append({"sheet": sheet, "cell": cell, "reason": reason})
    if seen | missing_seen != requested:
        return None
    return {
        "schema": _EXCEL_DISPLAY_SCHEMA,
        "source_hash": source_hash,
        "worker_version": data["worker_version"],
        "office_app": "excel",
        "office_version": data.get("office_version"),
        "worker_profile": {key: profile[key] for key in expected_profile},
        "cells": normalized,
        "missing": normalized_missing,
    }


def _extract_excel_display_upload(src: Path, options: dict, source_hash: str) -> bytes | None:
    url = office_probe._office_com_url()
    if not url:
        return None
    try:
        file_bytes = src.read_bytes()
    except OSError:
        return None
    fields = {
        "source_hash": source_hash,
        "cells_json": json.dumps(options, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    }
    body, ctype = office_convert._build_multipart(fields, "file", src.name, file_bytes)
    with base._convert_lock:
        return office_convert._post_multipart(url + "/extract-excel-display-upload", body, ctype, base._timeout_sec())


def extract_excel_display(src, targets: dict[str, set[str]]) -> dict | None:
    """XLS/XLSX の対象セルについて Microsoft Excel `Range.Text` と実効書式を得る。

    HTTP モードは原本 bytes を upload し、direct モードは同じ ps1 を one-shot 起動する。worker 不在・失敗・応答改ざん/欠落はすべて None で、呼び出し側は Linux 基本表示を維持する。
    """
    source = Path(src)
    if source.suffix.lower() not in _EXCEL_DISPLAY_EXTS or not source.is_file():
        return None
    options = _excel_display_options(targets)
    if options is None or not options["cells"]:
        return None
    try:
        source_hash = file_hash.sha256_hex(source)
    except OSError:
        return None
    requested = {(item["sheet"], item["cell"]) for item in options["cells"]}
    mode = office_probe.office_com_mode()
    if mode == "http":
        raw = _extract_excel_display_upload(source, options, source_hash)
    elif mode == "direct":
        raw = office_convert._run_direct_job(source, "excel_display", ".json", None, options=options)
    else:
        return None
    response = _validated_excel_display_response(raw, source_hash=source_hash, requested=requested)
    if response is None:
        base._log.warning("office_com excel display: 応答契約を検証できません: %s", source)
    return response
