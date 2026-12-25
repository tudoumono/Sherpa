"""変換の組（アーム）の呼び出し・来歴の書き込み・docx と xlsx の MD。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ... import json_io
from . import base, human_refresh, pptx_md, pdf_md


# OOXML 名前空間
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


# 抽出不完全の疑い（静かな部分抽出の検知）: 原本サイズに対し生成 MD が極端に小さければ疑いに計上する。
# 1MiB 超という下限で、小さい原本を除く。
_PARTIAL_SIZE_MIN_SOURCE_BYTES = 1024 * 1024
_PARTIAL_SIZE_MAX_MD_BYTES = 512


def _check_partial_extraction(rp: Path, md: str, rel: str, document, out: list[dict]) -> None:
    """静かな部分抽出の疑いを検知する（安価な整合チェックのみ）。

    失敗にはしない。疑いがあれば `out` へ `{"doc": rel, "basis": "size_ratio"|"xlsx_row_ratio", ...根拠の数値}` を
    1 文書 1 件だけ追記する（`size_ratio` を先に見る）。
    `document` の `sheet` 要素の `source_map["partial_extraction_suspected"]`（`_build_xlsx_ir` が判定済み）を読むだけで再判定しない。
    自己申告の打切り（`sheet.source_map["truncated"]`）がある文書は `size_ratio` 判定だけ省略する（生成 MD が小さいのは自己申告済みで正常）。
    xlsx_row_ratio 走査は打切りの有無に関わらず必ず実行する（他シートの疑いを消さないため）。
    """
    has_truncated_sheet = document is not None and any(
        e.type == "sheet" and isinstance(e.source_map, dict) and e.source_map.get("truncated")
        for e in document.elements)
    if not has_truncated_sheet:
        try:
            source_bytes = rp.stat().st_size
        except OSError:
            source_bytes = None
        if source_bytes is not None and source_bytes >= _PARTIAL_SIZE_MIN_SOURCE_BYTES:
            md_bytes = len(md.encode("utf-8"))
            if md_bytes < _PARTIAL_SIZE_MAX_MD_BYTES:
                out.append({"doc": rel, "basis": "size_ratio", "source_bytes": source_bytes, "md_bytes": md_bytes})
                return
    if document is not None:
        for e in document.elements:
            sm = e.source_map
            if e.type == "sheet" and isinstance(sm, dict) and sm.get("partial_extraction_suspected"):
                out.append({"doc": rel, "basis": "xlsx_row_ratio",
                           "declared_rows": sm.get("declared_rows"), "extracted_rows": sm.get("extracted_rows")})
                return


def _select_arm(path, enabled):
    """有効アームのうち最初に受理したアーム。無ければ None。"""
    for arm in enabled:
        if arm.accepts(path):
            return arm
    return None


def _convert_with_arms(path, enabled):
    """有効アームのうち最初に受理したアーム 1 本で変換する。返値 `(arm_name, ArmResult|None)`。受理アームが無ければ `(None, None)`。"""
    arm = _select_arm(path, enabled)
    if arm is None:
        return None, None
    return arm.name, arm.convert(path)


def _write_provenance(
    md_path: Path,
    arm_name: str,
    result,
    *,
    legacy_conversion: dict | None = None,
    extra_meta: dict | None = None,
) -> None:
    """変換来歴サイドカー `{md_path}.meta.json`（`{arm, method, confidence, notes}`）を書く（best-effort）。

    決定的（タイムスタンプなし・`sort_keys`）。ES の索引づくり（`sherpa/es/`）がこのサイドカーを読んでチャンクメタ（extraction_method/confidence）へ搬送する。
    """
    meta = {"arm": arm_name, "method": result.method,
            "confidence": result.confidence, "notes": list(result.notes)}
    if extra_meta:
        meta.update(extra_meta)
    if legacy_conversion is not None:
        meta["legacy_conversion"] = legacy_conversion
    try:
        json_io.write_text_atomic(
            md_path.parent / (md_path.name + ".meta.json"),
            json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    except OSError:
        pass


def to_markdown(path, *, pptx_ir=None) -> str | None:
    """Office ファイル → 決定的 Markdown 文字列。未対応形式・変換失敗は None。`pptx_ir`＝構築済みの pptx の document-ir（無ければ中で作る）。"""
    p = Path(path)
    ext = p.suffix.lower()
    try:
        if ext == ".docx":
            return _docx_md(p)
        if ext == ".pptx":
            return pptx_md._pptx_md(p, ir=pptx_ir)
        if ext == ".xlsx":
            return _xlsx_md(p)
        if ext == ".pdf":
            return pdf_md._pdf_md(p)
        if ext in base.RASTER_EVIDENCE_EXT:
            from .. import raster_evidence; from ..rag_render import api
            return api.render(raster_evidence.extract(p), source_name=p.name).markdown
    except Exception:
        return None                                          # 壊れ/非OOXML/想定外は未対応扱い
    return None


# ---- .docx（word/document.xml 直読み）----

def _para_text(p_el) -> str:
    """段落の本文。取り消し線・非表示の run は状態つきで書き、テキストボックスの中の文字は含めない（`ooxml.word.stated_text`）。"""
    from ..ooxml import word
    return word.stated_text(p_el)


def _heading_level(p_el) -> int | None:
    """段落スタイルが見出しなら 1-6 を返す（Heading1.. / 見出し1.. 両対応）。本文は None。"""
    style = p_el.find(f"{_W}pPr/{_W}pStyle")
    val = style.get(f"{_W}val") if style is not None else None
    if not val:
        return None
    m = re.search(r"(\d+)", val)
    lvl = int(m.group(1)) if m else 1
    if "Heading" in val or "見出し" in val or val.lower().startswith("h"):
        return max(1, min(6, lvl))
    if val.lower() in ("title", "subtitle"):
        return 1
    return None


def _table_md(tbl_el) -> str:
    rows = []
    for tr in tbl_el.findall(f"{_W}tr"):
        cells = []
        for tc in tr.findall(f"{_W}tc"):
            txt = " ".join(_para_text(p).strip() for p in tc.findall(f"{_W}p")).strip()
            cells.append(txt.replace("|", "\\|"))
        if cells:
            rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def _docx_md(p: Path) -> str | None:
    """DOCX の人間向け MD。document-ir（`arms/ooxml_arm._build_docx_ir`）を土台に `human_md.render_docx` へ委譲する。IR 構築に失敗すれば未対応（None）。"""
    from ..arms import ooxml_arm
    ir = ooxml_arm._build_docx_ir(p)
    return human_refresh._render_human_md(ir, p, ".docx") if ir is not None else None


# ---- .xlsx（openpyxl・値ベース）----

def _xlsx_md(p: Path) -> str | None:
    """XLSX の人間向け MD。document-ir（`arms/ooxml_arm._build_xlsx_ir`）を土台に `human_md.render_xlsx` へ委譲し、
    `ooxml/excel.py::regions()` が検出する表候補ごとに見出し＋パイプ表を出す。IR 構築に失敗すれば未対応（None）。
    """
    from ..arms import ooxml_arm
    ir = ooxml_arm._build_xlsx_ir(p)
    return human_refresh._render_human_md(ir, p, ".xlsx") if ir is not None else None
