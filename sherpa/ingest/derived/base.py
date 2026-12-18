"""派生物の部品で共通に使う、ログ・拡張子の集合・層の場所の解決。"""
from __future__ import annotations

import logging
from pathlib import Path

from ..derived_swap import _RETIRED_SUFFIX, _STAGING_SUFFIX  # noqa: F401


# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる
_log = logging.getLogger("sherpa.ingest.convert")

CONVERTIBLE_EXT = {".docx", ".xlsx", ".pptx"}                 # OOXML＝常時 MD化（外部ライブラリ不要）
RASTER_EVIDENCE_EXT = frozenset({".png", ".jpg", ".jpeg"})    # OCRなしで存在・位置・hashをEvidence化
LEGACY_OFFICE_EXT = frozenset({".doc", ".xls", ".ppt"})
EVIDENCE_EXT = frozenset({".xlsx", ".docx", ".pptx", ".pdf"}) | RASTER_EVIDENCE_EXT | LEGACY_OFFICE_EXT
PDF_EXT = {".pdf"}                                            # PDF はテキスト層を抽出（同梱既定バックエンド pypdf）
# ラスタ画像（視覚読み取りアーム `vision`＝VLM の対象）。vision 有効かつ VLM 実効可のときだけ MD 化候補になる
# （既定では画像は grep 専用の素ファイル）。
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}
OFFICE_EXT = CONVERTIBLE_EXT | PDF_EXT | set(LEGACY_OFFICE_EXT)   # Office/PDF 一括（未対応含む）


def _archive_also_root(world: str | None) -> Path | None:
    """アーカイブ取り込み（zip/tar(.gz)/tgz）: `world` が分かれば、その展開先（`worlds.archives_dir`）を返す。

    `scope_infer.safe_files(wd, also=...)` へ渡すための唯一の入口で、原本ツリー走査（変換・drift 判定・軽量再生成）の全箇所が共有する。
    展開先は doc_id と同じ相対パス構造を持つため、`wd` と合わせて歩いた `rel` は派生物の置き場キーにそのまま使える
    （原本ツリーへは書かない）。`world` 不明なら None（合流なし）。
    """
    if not world:
        return None
    from ... import worlds
    return worlds.archives_dir(world)


def _remove_marker(dr: Path, name: str):
    """失敗時に stale な版マーカーを消す（現行値のマーカーが残ると drift=False になり修復フックが走らなくなる）。best-effort。"""
    try:
        (dr / name).unlink(missing_ok=True)
    except OSError:
        pass


def _within(p: Path, parent: Path) -> bool:
    return p == parent or parent in p.parents


# ---- 安全な差し替え（世代公開） ----
# 公開中の派生ディレクトリを先に全消しせず、別ディレクトリへ作り切ってから改名 2 回で差し替える。
# 失敗時はステージングを捨てるだけで公開中の内容は無傷。


# ---- 派生物の 3 層（md／rag／ir）----
# 派生物は md（人間用）／rag（RAG 正本＋証跡）／ir（中間表現）の 3 層に物理分離する。
# 呼び出し元は `derived_md_dir(world)` だけを渡し、rag/ir はその兄弟として導出する。
# `.arms_sig`/`.document_ir_sig`/`.evidence_ir_sig`/`.rag_sig`/`.human_md_es_sig`/`.world_sig` 等の資料フォルダ単位マーカーは md 層に置く。
def _sibling_layer_dir(md_variant: Path, layer: str) -> Path:
    """`md_variant`（公開中／ステージング／退避のいずれかの md 層パス）と同じ変種の `layer`（'rag'|'ir'）兄弟ディレクトリを返す。
    staging/retired サフィックスも一致させる。
    """
    name = md_variant.name
    for suffix in (_STAGING_SUFFIX, _RETIRED_SUFFIX):
        if name.endswith(suffix):
            return md_variant.parent / (layer + suffix)
    return md_variant.parent / layer


# `.derived.json`（sidecar マニフェスト）が記録する 5 種の sidecar 種別（`_MANIFEST_SIDECAR_SUFFIXES`）がどの層へ置かれるか。
# 中間（ir）: evidence/context/derived/ocr_route の各 json。RAG 正本（rag）: rag.md・rag_chunks.jsonl・assets/。人間用（md）: md・md.meta.json。
_LAYER_FOR_SIDECAR_SUFFIX = {
    ".md": "md",
    ".md.meta.json": "md",
    ".evidence.json": "ir",
    ".context.json": "ir",
    ".derived.json": "ir",
    ".ocr_route.json": "ir",
    ".rag.md": "rag",
    ".rag_chunks.jsonl": "rag",
}
