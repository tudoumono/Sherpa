"""今 MD 化できる拡張子と、有効な変換の組（アーム）の印。"""
from __future__ import annotations

from pathlib import Path

from . import base


def _pdf_backend() -> str | None:
    """利用可能な PDF テキスト抽出バックエンド名（優先順 pdfium > pypdf > pdfminer.six）。無ければ None。

    pypdfium2・pypdf は requirements.txt に同梱既定。いずれも到達不可なら PDF は「未対応」と表示する。
    テキスト層のみ（スキャン画像の視覚読み取りは vision）。
    """
    for name, mod in (("pdfium", "pypdfium2"), ("pypdf", "pypdf"), ("pdfminer", "pdfminer.high_level")):
        try:
            __import__(mod)
            return name
        except Exception:
            continue
    return None


def pdf_available() -> bool:
    return _pdf_backend() is not None


def convertible_exts() -> set:
    """今 MD 化できる拡張子。有効アーム（管理画面の取り込み設定）が担当し、かつ現時点で変換可能な拡張子の和集合。

    - OOXML: ooxml アームが有効なとき。
    - 旧形式（.doc/.xls/.ppt）: ooxml 有効かつ変換バックエンド到達可（`legacy_convert.convert.legacy_exts()` が非空）のとき。
    - PDF: `pdf_text` または `vision` のいずれかが到達可なら変換候補（担当は `pdf_escalation_target` が決める）。
    - ラスタ画像: vision（VLM 実効可）のときのみ（`_image_convertible` と一致）。
    """
    from .. import arms as _arms
    from ..arms.legacy_convert import convert
    names = set(_arms.enabled_arm_names())
    exts: set = set()
    if "ooxml" in names:
        exts |= base.CONVERTIBLE_EXT                              # OOXML＝常時 MD化できる（外部ライブラリ不要）
        exts |= convert.legacy_exts()                # 旧形式は①OOXML 経由で MD化＝ooxml 有効時のみ
    if ("pdf_text" in names and pdf_available()) or _pdf_escalation_available(names):
        exts |= base.PDF_EXT                                      # PDF はテキスト/VLM のいずれか到達可なら
    exts |= base.RASTER_EVIDENCE_EXT                              # PNG/JPEGはOCRなしでもEvidence/RAG化できる
    if _image_convertible(names):
        exts |= base.IMAGE_EXT                                    # その他ラスタ画像は vision（VLM）が到達可なら
    return exts


def _vision_pdf_ready(names) -> bool:
    """vision（VLM 視覚読み取り・⑤）が有効 かつ PDFium で PDF をラスタライズできるか。"""
    if "vision" not in names:
        return False
    from ..arms import vision_arm
    return vision_arm.pdf_rasterize_available() and vision_arm.vlm_usable()


def _vision_image_ready(names) -> bool:
    """vision（VLM 視覚読み取り・⑤）が有効 かつ VLM が実効可か（画像はラスタ化不要）。"""
    if "vision" not in names:
        return False
    from ..arms import vision_arm
    return vision_arm.vlm_usable()


def _image_convertible(names) -> bool:
    """ラスタ画像を今 MD化できるか（vision＝VLM 実効可のときのみ）。"""
    return _vision_image_ready(names)


def _pdf_escalation_available(names) -> bool:
    """vision がPDFの視覚読み取りに到達可能か（PDFを変換候補にできるか）。"""
    return _vision_pdf_ready(names)


# ---- アーム構成 drift（`.arms_sig` マーカー）----
# 派生 MD を作った時の有効アーム構成の署名を派生 dir に残し、構成が変わったら署名同一でも作り直す。
_ARMS_SIG_MARKER = ".arms_sig"                               # 派生MD を作った時の有効アーム構成を記録


def _arms_sig(arm_names, backend: str | None, legacy: str | None = None,
              vlm: str | None = None) -> str:
    """有効アーム構成の決定的署名（順序安定）: 有効アーム名（ソート）＋ PDF バックエンド＋ legacy 変換バックエンド＋ VLM の実効可用性。

    `vlm` はアーム有効かつ実際に使えるときだけ非 "none"（provider/model/クラウド許可の切替でも変わる）。
    エンジンのバージョンは含めない。
    document-ir のスキーマ/抽出器版はここに含めない: `es.freshness._arms_config_sig()` がこの署名を ES の `needs_reindex` 判定に使うため、
    IR 版を混ぜると全資料フォルダの ES 再索引を誘発する。IR 版の drift は別マーカー（`_DOCUMENT_IR_SIG_MARKER`／`document_ir_sig_drift`）で判定する。
    `;md=`/`;ocr=` 成分は含めない。
    """
    return ("arms=" + ",".join(sorted(arm_names))
            + ";pdf=" + (backend or "none")
            + ";legacy=" + (legacy or "none")
            + ";vlm=" + (vlm or "none"))


def _current_arms_sig() -> str:
    """今の有効アーム構成＋各アームの実効可用性（PDF バックエンド／legacy／VLM）の署名。document-ir 版は含まない。"""
    from .. import arms as _arms
    from ..arms import vision_arm; from ..arms.legacy_convert import convert
    names = set(_arms.enabled_arm_names())
    vlm = vision_arm.sig_value(names)                # ⑤ VLM: provider/model/クラウド許可の変化で drift
    return _arms_sig(_arms.enabled_arm_names(), _pdf_backend(),
                     convert.legacy_sig_value(), vlm)


def _write_arms_sig_marker(dr: Path):
    """派生MD ビルド時の有効アーム構成署名を派生 dir に残す（後の drift 判定用・best-effort）。"""
    try:
        (dr / _ARMS_SIG_MARKER).write_text(_current_arms_sig(), encoding="utf-8")
    except OSError:
        pass


def arms_sig_drift(derived_md_dir) -> bool:
    """派生 MD を作った時と今でアーム構成（有効アーム＋PDF バックエンド）が変わったか。

    True なら sync が署名同一でも派生を作り直すべき。マーカー皆無は既定アーム＋バックエンド無しを基準に判定する。
    marker が在って不一致でも、dir が書けない場合は書込不能 probe（`_dir_writable`）で据え置く
    （再ビルドで marker を更新できず毎 sync フルリビルドになるのを避ける）。
    """
    d = Path(derived_md_dir)
    cur = _current_arms_sig()
    sig_path = d / _ARMS_SIG_MARKER
    if sig_path.is_file():
        try:
            mismatched = sig_path.read_text(encoding="utf-8").strip() != cur
        except OSError:
            return True
        if mismatched and not _dir_writable(d):
            base._log.warning(
                "派生 dir に arms_sig marker を書けないため drift 再ビルドを見送ります: %s", d)
            return False
        return mismatched
    from .. import arms as _arms
    # マーカー皆無＝既定構成・バックエンド無しを基準に判定。marker が書けない dir は警告して据え置く（dir を直せば次の sync で再ビルドが走る）
    drift = _arms_sig(_arms.DEFAULT_ARMS, "none", "none") != cur
    if drift and not _dir_writable(d):
        base._log.warning(
            "派生 dir に arms_sig marker を書けないため drift 再ビルドを見送ります: %s", d)
        return False
    return drift


def _dir_writable(d: Path) -> bool:
    """`d` に小ファイルを作成→削除できるか（arms_sig marker を永続できる dir かの probe）。"""
    probe = d / (_ARMS_SIG_MARKER + ".probe")
    try:
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False
