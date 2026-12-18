"""派生物の版の印（document-ir・人向け MD・Evidence・rag・OCR の観測）の今の値・書き込み・ずれの判定。"""
from __future__ import annotations

from pathlib import Path

from .. import ocr_switch
from . import base, human_refresh


# ---- document-ir 版 drift ----
# `.arms_sig` とは別マーカーにする（IR 版の更新で ES 再索引を誘発しないため）。IR 版の更新は
# `document_ir_sig_drift`→`refresh_document_ir` の軽量経路で解決し、`runs.change_sync.sync` がこれに続けて
# evidence/rag（RAG_ES 有効時は ES 索引）まで連鎖再生成する。
_DOCUMENT_IR_SIG_MARKER = ".document_ir_sig"


def _current_document_ir_sig() -> str:
    """今の document-ir 版（JSON 形式のスキーマ版＋DOCX/PPTX/XLSX 各抽出処理の版）の署名。

    drift 判定（`document_ir_sig_drift`）はこの署名全体を 1 つのマーカーとして比較する。
    どれか 1 つの抽出器だけの更新でも、`refresh_document_ir` は資料フォルダ内の全 OOXML 文書を再生成する。
    """
    from .. import document_ir
    from ..arms import ooxml_arm
    return (f"schema={document_ir.DOCUMENT_IR_SCHEMA_VERSION};"
            f"docx={ooxml_arm.DOCX_EXTRACTOR_VERSION};pptx={ooxml_arm.PPTX_EXTRACTOR_VERSION};"
            f"xlsx={ooxml_arm.XLSX_EXTRACTOR_VERSION}")


def _write_document_ir_sig_marker(dr: Path):
    """IR 生成/再生成時の document-ir 版を派生 dir に残す（`_write_arms_sig_marker` と同型・best-effort）。"""
    try:
        (dr / _DOCUMENT_IR_SIG_MARKER).write_text(_current_document_ir_sig(), encoding="utf-8")
    except OSError:
        pass


def write_document_ir_sig_marker(derived_md_dir) -> None:
    """`.document_ir_sig` を現行値で確定する公開ヘルパ。

    `refresh_document_ir` を `write_document_ir_sig_marker=False` で呼んだ場合、確定は連鎖した evidence/rag
    （RAG_ES 有効時は ES 反映）の成否を確認できる呼び出し元（`worker`）が行う。
    """
    _write_document_ir_sig_marker(Path(derived_md_dir))


def settle_document_ir_sig_for_notices(wd, derived, *, world: str | None = None) -> bool:
    """`.document_ir_sig` が無く、Evidence IR が今の版（`.evidence_ir_sig`）で、`evidence.json` を持たない OOXML 原本が失敗の知らせの文書だけなら、印を現行値で確定する。

    失敗の知らせの文書の IR 失敗は失敗の一覧で管理する（`build_derived` と同じ扱い）。印が無いまま残った旧い派生が、
    更新のたびに全 OOXML の再パースと下流の作り直しを呼ぶのを止める。知らせの文書が 1 件も無い・Evidence IR が今の版でない・
    知らせ以外に `evidence.json` を持たない文書があるときは何もしない。
    """
    from ... import scope_infer as si
    from ..arms import ooxml_arm
    dr = Path(derived)
    if (dr / _DOCUMENT_IR_SIG_MARKER).exists() or evidence_ir_sig_drift(dr):
        return False
    dr_ir = base._sibling_layer_dir(dr, "ir")
    notices = 0
    for rp, rel in si.safe_files(Path(wd).resolve(), also=base._archive_also_root(world)):
        ext = rp.suffix.lower()
        if ext not in ooxml_arm._IR_EXTS or human_refresh._is_skipped_original(rp, ext):
            continue
        if human_refresh._md_is_failure_notice(dr, rel):
            notices += 1
        elif not (dr_ir / (rel + ".evidence.json")).is_file():
            return False
    if notices == 0:
        return False
    _write_document_ir_sig_marker(dr)
    return (dr / _DOCUMENT_IR_SIG_MARKER).exists()


def document_ir_sig_drift(derived_md_dir) -> bool:
    """派生を作った時と今で document-ir 版が変わったか（マーカー無し/読めない/不一致で True）。

    `arms_sig_drift` と違い、書込不能 dir の据え置き probe は行わない。
    """
    sig_path = Path(derived_md_dir) / _DOCUMENT_IR_SIG_MARKER
    if not sig_path.is_file():
        return True
    try:
        return sig_path.read_text(encoding="utf-8").strip() != _current_document_ir_sig()
    except OSError:
        return True


# ---- 人間向け MD（human_md）版 drift ----
# `{rel}.md` の版は rel ごとに `{rel}.derived.json` の `asset_versions.human_md` へ書く
# （1 文書だけの選択的再生成のため。資料フォルダ単位のマーカーにはしない）。


def _current_human_md_sig() -> str:
    """今の人間向け MD（`human_md`）の版。レンダラの版に加え、レンダラが消費する docx/xlsx 抽出器の版も含める。"""
    from .. import human_md
    from ..arms import ooxml_arm
    return (f"renderer={human_md.HUMAN_MD_RENDERER_VERSION};"
            f"docx={ooxml_arm.DOCX_EXTRACTOR_VERSION};xlsx={ooxml_arm.XLSX_EXTRACTOR_VERSION}")


def _current_pdf_human_md_sig() -> str:
    """今の PDF 人向け MD（`human_md.render_pdf`／`render_pdf_without_text`）の版。PDF の変換キャッシュの鍵と、`rag_sidecars_missing` の再生成判定に使う。

    OCR の形は環境変数だけで決める（`ocr_switch.convert_mode_on`）。管理画面の入切は含めない。
    """
    from .. import human_md
    return f"{human_md.PDF_HUMAN_MD_VERSION};ocr={'on' if ocr_switch.convert_mode_on() else 'off'}"


# ---- human_md の ES 反映 drift（資料フォルダ単位・ホールドバック方式・`.rag_sig` と同型）----
# `asset_versions.human_md`（render 済みか）とは別物で、ES がこの版まで索引反映できたかを表す。
# bulk の成否は `worker` しか確認できないため、マーカーの確定は `worker` が行う。
_HUMAN_MD_ES_SIG_MARKER = ".human_md_es_sig"


def _write_human_md_es_sig_marker(dr: Path) -> bool:
    try:
        (dr / _HUMAN_MD_ES_SIG_MARKER).write_text(_current_human_md_sig(), encoding="utf-8")
        return True
    except OSError:
        base._log.warning(
            "`.human_md_es_sig` マーカーの書込に失敗しました（次回 sync も pending のまま再試行）: %s", dr)
        return False


def confirm_human_md_es_sig(wd, derived, *, world: str | None = None) -> bool:
    """`.human_md_es_sig` を現行値で確定する（ES が bulk 成功でこの版まで追随できたと記録する）。

    `worker` が `es.build.index_world()` の戻り値に失敗（`error` キー）が無いときだけ呼ぶ。
    render 側（`human_md_sig_drift`）に未追随の rel が残る間は確定しない。
    確定できたら True、見送り・書込失敗は False（呼び出し元は失敗として扱う）。`world` は `human_md_sig_drift` へ転送する。
    """
    wd = Path(wd).resolve()
    dr = Path(derived)
    if human_refresh.human_md_sig_drift(wd, dr, world=world):
        return False
    return _write_human_md_es_sig_marker(dr)


def drop_human_md_es_sig_marker(derived_md_dir) -> bool:
    """`.human_md_es_sig` を明示的に未確定へ戻す（`drop_rag_sig_marker` と同型）。

    再索引を始める前に必ず呼ぶ（呼ばないと、確定済みマーカーが残ったまま bulk が部分失敗しても meta に確定値が書かれる）。
    成功時 True、削除失敗（`OSError`）時は False（呼び出し元はログに残して再索引を続行してよい）。
    """
    try:
        (Path(derived_md_dir) / _HUMAN_MD_ES_SIG_MARKER).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def human_md_es_sig_drift(derived) -> bool:
    """ES がまだ現行の human_md 版まで追随できていないか（マーカー欠落/不一致で True）。

    `es.freshness._human_md_config_sig()` が pending 判定に使う（世界単位・`rag_sig_drift` と同型）。
    """
    sig_path = Path(derived) / _HUMAN_MD_ES_SIG_MARKER
    if not sig_path.is_file():
        return True
    try:
        return sig_path.read_text(encoding="utf-8").strip() != _current_human_md_sig()
    except OSError:
        return True


# ---- Canonical Evidence IR 版 drift ----
# Document IR は置換せず並行生成する。Evidence IR の schema/parser 変更だけで MD や既存 IR を作り直さないよう、
# 独立マーカーと軽量 refresh を持つ。
_EVIDENCE_IR_SIG_MARKER = ".evidence_ir_sig"


def _current_evidence_ir_sig() -> str:
    """現在のEvidence IR契約、parser profile、通常生成対象の抽出器版の署名。"""
    from .. import (
        evidence_ir, evidence, excel_display, legacy_provenance, office_native_display, raster_evidence,
    )
    from ..arms import ooxml_arm

    return (f"schema={evidence_ir.EVIDENCE_IR_SCHEMA_VERSION};"
            f"parser={evidence_ir.EVIDENCE_PARSER_PROFILE};"
            f"xlsx={ooxml_arm.XLSX_EXTRACTOR_VERSION};docx={ooxml_arm.DOCX_EXTRACTOR_VERSION};"
            f"pptx={ooxml_arm.PPTX_EXTRACTOR_VERSION};"
            f"xlsx_adapter={evidence.XLSX_ADAPTER_VERSION};"
            f"docx_adapter={evidence.DOCX_ADAPTER_VERSION};"
            f"pptx_adapter={evidence.PPTX_ADAPTER_VERSION};"
            f"pdf_adapter={evidence.PDF_ADAPTER_VERSION};"
            f"xlsx_display={excel_display.EXCEL_DISPLAY_PROFILE};"
            f"office_native={office_native_display.config_signature()};"
            f"raster_adapter={raster_evidence.RASTER_ADAPTER_VERSION};"
            f"legacy_adapter={legacy_provenance.LEGACY_PROVENANCE_ADAPTER_VERSION}")


def _write_evidence_ir_sig_marker(dr: Path):
    """Evidence IR生成時の版を派生directoryへ残す（best-effort）。"""
    try:
        (dr / _EVIDENCE_IR_SIG_MARKER).write_text(_current_evidence_ir_sig(), encoding="utf-8")
    except OSError:
        pass


def evidence_ir_sig_drift(derived_md_dir) -> bool:
    """派生を作った時と現在でEvidence IR版が変わったか。"""
    sig_path = Path(derived_md_dir) / _EVIDENCE_IR_SIG_MARKER
    if not sig_path.is_file():
        return True
    try:
        return sig_path.read_text(encoding="utf-8").strip() != _current_evidence_ir_sig()
    except OSError:
        return True


# ---- Evidence IR 由来の pipe-free RAG 表現版 drift ----
_RAG_SIG_MARKER = ".rag_sig"


def _current_rag_sig() -> str:
    """Evidence 版を包含する RAG renderer/chunker の署名。"""
    from .. import ai_observation, metafile_text; from ..rag_render import base as rag_render_base; from ..doc_context import core

    return (f"renderer={rag_render_base.RAG_RENDERER_VERSION};"
            f"chunker={rag_render_base.RAG_CHUNKER_VERSION};"
            f"observation={ai_observation.AI_OBSERVATION_SCHEMA_VERSION}/"
            f"{ai_observation.AI_OBSERVATION_RESOLVER_VERSION};"
            f"context={core.CONTEXT_IR_SCHEMA_VERSION}/{core.CONTEXT_ANALYZER_VERSION};"
            f"docx_context={core.DOCX_CONTEXT_ANALYZER_VERSION};"
            f"pptx_context={core.PPTX_CONTEXT_ANALYZER_VERSION};"
            f"pdf_context={core.PDF_CONTEXT_ANALYZER_VERSION};"
            f"identifier_roles={core.IDENTIFIER_ROLE_ANALYZER_VERSION};"
            f"identifier_metadata={core.IDENTIFIER_METADATA_SCHEMA_VERSION}/"
            f"{core.IDENTIFIER_MAX_MENTIONS_PER_CHUNK};"
            f"metafile_text={metafile_text.METAFILE_EXTRACT_VERSION};"
            f"evidence={_current_evidence_ir_sig()}")


def _write_rag_sig_marker(dr: Path):
    try:
        (dr / _RAG_SIG_MARKER).write_text(_current_rag_sig(), encoding="utf-8")
    except OSError:
        pass


def write_rag_sig_marker(derived_md_dir) -> None:
    """`.rag_sig` を現行値で確定する公開ヘルパ。

    `refresh_evidence_ir`/`refresh_rag` を `write_rag_sig_marker=False` で呼んだ場合、確定は ES 反映の成否を確認できる
    呼び出し元（`worker`）が、成功時だけ行う。
    """
    _write_rag_sig_marker(Path(derived_md_dir))


def drop_rag_sig_marker(derived_md_dir) -> bool:
    """`.rag_sig` を明示的に未確定へ戻す。削除失敗を検知できる（`_remove_marker` は `OSError` を握り潰す）。成功時 True、削除失敗時は False。"""
    try:
        (Path(derived_md_dir) / _RAG_SIG_MARKER).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def rag_sig_drift(derived_md_dir) -> bool:
    sig_path = Path(derived_md_dir) / _RAG_SIG_MARKER
    if not sig_path.is_file():
        return True
    try:
        return sig_path.read_text(encoding="utf-8").strip() != _current_rag_sig()
    except OSError:
        return True
