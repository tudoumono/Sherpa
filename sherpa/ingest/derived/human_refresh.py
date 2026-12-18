"""人向け MD だけの軽い作り直しと、その対象の見分け。"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from ... import json_io
from ...store.replace_rows import ReplaceRow
from .. import derived_numbers
from .. import text_kind
from . import base, sigs, evidence_build, conv_cache, refresh, pptx_md


_LEGACY_HUMAN_MD_EXT = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}


def _md_is_from_ooxml_arm(dr: Path, rel: str) -> bool:
    """既存の `{rel}.md` が ooxml アーム由来か（失敗の注記などを作り直しで上書きしない）。"""
    try:
        meta = json.loads((dr / (rel + ".md.meta.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("arm") == "ooxml"


def _md_is_from_pdf_text_arm(dr: Path, rel: str) -> bool:
    """既存の `{rel}.md` が pdf_text アーム由来か（失敗の知らせ・vision 由来は作り直しの対象にしない）。"""
    try:
        meta = json.loads((dr / (rel + ".md.meta.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("arm") == "pdf_text"


def _md_is_failure_notice(dr: Path, rel: str) -> bool:
    """既存の `{rel}.md` が失敗の知らせ（`evidence_notice`）か。軽量再生成と版の判定は、知らせの文書を対象から外す。"""
    try:
        meta = json.loads((dr / (rel + ".md.meta.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return evidence_build.failure_notice_reason(meta) is not None


def _legacy_human_md_source(rp: Path, rel: str, dr: Path) -> Path | None:
    """旧形式 `.doc`/`.xls` の人間向け MD を作り直すための、キャッシュ済みの変換後 OOXML を返す。

    変換は再実行しない。変換キャッシュ（`legacy_convert.cache.ensure_ooxml` の `{rel}{ext}` と `.key`）が無ければ None。
    既存の `{rel}.md` が ooxml アーム由来でない場合も None。
    """
    from ..arms.legacy_convert import cache

    target_ext = _LEGACY_HUMAN_MD_EXT.get(rp.suffix.lower())
    if target_ext is None:
        return None
    cache_path = cache.cache_root_for(dr) / (rel + target_ext)
    key_path = Path(str(cache_path) + ".key")
    try:
        if (not cache_path.is_file() or key_path.read_text(encoding="utf-8").strip()
                != cache._source_key(rp)):
            return None
        meta = json.loads((dr / (rel + ".md.meta.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cache_path if isinstance(meta, dict) and meta.get("arm") == "ooxml" else None


def human_md_sig_drift(wd, derived, *, world: str | None = None) -> bool:
    """素の docx/xlsx のうち、`{rel}.md` の版が現在の `_current_human_md_sig()` と食い違う rel が 1 件でもあれば True。

    - `world`（アーカイブ取り込み）を渡すと zip/tar 展開先（`_archive_also_root`）も評価する。
    - `.md` sidecar の有無では絞り込まない（空の xlsx 等は `.md` を持たないのが正当だが、`asset_versions.human_md` は評価する）。
      マニフェストが読めない rel は drift あり。legacy `.doc`/`.xls` は変換キャッシュが残っているものだけが対象。
    - 有効アームに従う: `ooxml` アームが無効の間は対象から外す。
    """
    from .. import arms as _arms
    from ... import scope_infer as si
    if "ooxml" not in _arms.enabled_arm_names():
        return False
    wd = Path(wd).resolve()
    dr = Path(derived)
    dr_ir = base._sibling_layer_dir(dr, "ir")          # `.derived.json` マニフェストは ir 層
    current = sigs._current_human_md_sig()
    for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)):
        if rp.suffix.lower() not in (".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"):
            continue
        if rp.suffix.lower() in _LEGACY_HUMAN_MD_EXT and _legacy_human_md_source(rp, rel, dr) is None:
            continue
        if rp.suffix.lower() == ".pptx" and not _md_is_from_ooxml_arm(dr, rel):
            continue
        if _is_skipped_original(rp, rp.suffix.lower()):
            # 秘匿名は `{rel}.derived.json` マニフェストを持たない（`_is_sensitive_original` 参照）。除外しないと drift が恒常 True になる
            continue
        if _md_is_failure_notice(dr, rel):
            # 失敗の知らせは `asset_versions.human_md` を持たない。失敗は失敗の一覧で管理し、版の判定には入れない
            continue
        manifest = json_io.read_json(dr_ir / (rel + refresh._DERIVED_MANIFEST_SUFFIX), default=None)
        versions = manifest.get("asset_versions") if isinstance(manifest, dict) else None
        recorded = versions.get("human_md") if isinstance(versions, dict) else None
        if recorded != current:
            return True
    return False


def _is_sensitive_original(rp: Path, ext: str) -> bool:
    """秘匿名（`text_kind.is_sensitive`）の原本かどうかを判定する唯一の入口。

    変換ループ・欠落検知（`rag_sidecars_missing`）・軽量再生成（`refresh_human_md`/`refresh_document_ir`/`refresh_evidence_ir`）は
    全てこの関数経由で判定する（判定が分散すると秘匿本文が派生ツリーへ平文で書き出される）。
    秘匿名の原本は派生 MD/IR/Evidence/RAG もマニフェストも持たない。
    """
    return text_kind.is_sensitive(rp.name, ext)


def _is_skipped_original(rp: Path, ext: str) -> bool:
    """原本の木を歩く全ループが変換・判定の対象から外す原本か（秘匿名＋ロックファイル等のノイズ）。

    変換ループ・drift 判定・軽量再生成・欠落検知は、この関数だけで除外を判定する（判定が分散すると一部のループだけ対象に残る）。
    """
    return _is_sensitive_original(rp, ext) or text_kind.is_noise(rp.name, ext)


def _evidence_notes(path: Path, *, ir=None, slide_size=None, inline=False):
    """人用 Markdown の注記（状態・関係・未解析／未対応の通知）の元になる Evidence IR を作る。作れなければ None（注記なしで続ける）。"""
    from .. import evidence as ingest_evidence, human_md

    try:
        evidence = ingest_evidence.extract(path, legacy_ir=ir)
    except Exception:
        base._log.warning("人用 Markdown の注記に使う Evidence IR を作れませんでした: %s", path.name, exc_info=True)
        return None
    return human_md.EvidenceNotes(evidence, slide_size=slide_size, inline=inline)


def _needs_object_notes(path: Path, ir, ext: str) -> bool:
    """図形・画像・OLE・取り消し線のセルなど、注記を付ける対象が原本にありそうか（無いなら Evidence IR を作らない）。"""
    try:
        with zipfile.ZipFile(path) as z:
            if ext == ".xlsx":
                return (any(n.startswith(("xl/drawings/", "xl/embeddings/")) for n in z.namelist())
                        or any(e.type == "strike_text"
                               or (e.type == "table" and (e.source_map.get("hidden_rows") or e.source_map.get("hidden_columns")))
                               for e in ir.elements))
            data = z.read("word/document.xml")
    except (OSError, KeyError, zipfile.BadZipFile):
        return False
    return any(token in data for token in (b"<w:drawing", b"<w:pict", b"<w:object", b"<mc:AlternateContent"))


def _render_human_md(ir, path: Path, ext: str) -> str | None:
    """docx/xlsx の document-ir から人間向け MD を作る（WMF/EMF 図の文字は原本パッケージから拾って添える）。

    図形・画像・OLE などがあれば、Evidence IR から状態・関係・未解析／未対応の通知を作り、対象の位置に「※」の行で足す。
    """
    from .. import human_md, metafile_text

    notes = _evidence_notes(path, ir=ir) if _needs_object_notes(path, ir, ext) else None
    if ext == ".docx":
        docx_notes = None
        if notes is not None:
            with zipfile.ZipFile(path) as z:
                docx_notes = human_md.docx_notes(z.read("word/document.xml"), notes)
        return human_md.render_docx(ir, figure_texts=metafile_text.docx_figure_texts(path), notes=docx_notes)
    return human_md.render_xlsx(ir, figure_texts=metafile_text.xlsx_figure_texts(path), notes=notes)


@derived_numbers.rewrites_layers("md")
def refresh_human_md(wd, derived, *, row: ReplaceRow, world: str | None = None) -> dict:
    """人間向け `{rel}.md` だけの軽量再生成。

    `human_md_sig_drift` が対象とする rel だけを選び、document-ir を作り直して `human_md.render_docx`/`render_xlsx` へ渡し、`{rel}.md` だけを書き換える
    （`.document.json`/`.evidence.json`/`.rag.md`/`.rag_chunks.jsonl`・ES 索引・各 sig マーカーには触れない）。
    - legacy `.doc`/`.xls`: 変換キャッシュが残っているものだけ、そのキャッシュから作り直す（無ければ据え置き）。
    - IR が構築でき本文が無いと確認できた rel は `asset_versions.human_md` を現行版で確定し、`.md` は書かない。
    - 失敗した rel は `human_md_failed`/`human_md_failures` へ計上し、`asset_versions.human_md` を更新しない（次回 sync が再試行する）。
    - `world`・有効アームの扱いは `human_md_sig_drift` と同じ（`ooxml` アームが無効の間は何もしない）。
    """
    from .. import arms as _arms
    from ... import scope_infer as si
    from ..arms import ooxml_arm

    if "ooxml" not in _arms.enabled_arm_names():
        return {"human_md_generated": 0, "human_md_failed": 0, "human_md_failures": []}
    derived_numbers.begin(row, "md")
    wd = Path(wd).resolve()
    dr = Path(derived)
    dr_rag = base._sibling_layer_dir(dr, "rag")
    dr_ir = base._sibling_layer_dir(dr, "ir")          # `.derived.json` マニフェストは ir 層
    current = sigs._current_human_md_sig()
    generated = failed = 0
    failures: list[dict] = []
    drop_cache = conv_cache._conv_cache_dropper(wd, dr)
    for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)):
        ext = rp.suffix.lower()
        if ext not in (".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"):
            continue
        source = rp
        if ext in _LEGACY_HUMAN_MD_EXT:
            # 旧形式はキャッシュ済みの変換後 OOXML から作り直す（無ければ据え置き・変換は再実行しない）。
            source = _legacy_human_md_source(rp, rel, dr)
            if source is None:
                continue
            ext = _LEGACY_HUMAN_MD_EXT[ext]
        elif ext == ".pptx" and not _md_is_from_ooxml_arm(dr, rel):
            continue
        if _is_skipped_original(rp, rp.suffix.lower()):
            # 秘匿名は human_md を持たない（`_is_sensitive_original` 参照）。除外しないと秘匿本文が `{rel}.md` へ平文で書き出される
            continue
        if _md_is_failure_notice(dr, rel):
            # 失敗の知らせの `.md` だけを書き換えると、Evidence・RAG が知らせのまま `.md` だけ正しい混在になる
            continue
        manifest = json_io.read_json(dr_ir / (rel + refresh._DERIVED_MANIFEST_SUFFIX), default=None)
        versions = manifest.get("asset_versions") if isinstance(manifest, dict) else None
        recorded = versions.get("human_md") if isinstance(versions, dict) else None
        if recorded == current:
            continue
        ir = None
        if ext != ".pptx":                            # pptx の MD は document-ir を経由しない
            try:
                ir = ooxml_arm._build_docx_ir(source) if ext == ".docx" else ooxml_arm._build_xlsx_ir(source)
            except Exception as e:
                failed += 1
                failures.append({"doc": rel, "reason": f"ir_build_failed:{e.__class__.__name__}"})
                continue
            if ir is None:
                failed += 1
                failures.append({"doc": rel, "reason": "ir_build_failed"})
                continue
        try:
            md = pptx_md._pptx_md(source) if ext == ".pptx" else _render_human_md(ir, source, ext)
            if md is not None:
                json_io.write_text_atomic(dr / (rel + ".md"), md)
            # md is None（docx のみ）は失敗ではなく正当な空＝.md は書かず manifest だけ確定させる
        except OSError as e:
            failed += 1
            failures.append({"doc": rel, "reason": f"write_failed:{e.__class__.__name__}"})
            continue
        except Exception as e:
            failed += 1
            failures.append({"doc": rel, "reason": f"unexpected:{e.__class__.__name__}"})
            base._log.warning(
                "human_md の軽量再生成中に想定外の例外が発生しました: %s", rel, exc_info=True)
            continue
        if not refresh._write_derived_sidecar_manifest(dr, dr_rag, dr_ir, rel, human_md_sig=current):
            failed += 1
            failures.append({"doc": rel, "reason": "manifest_write_failed"})
            continue
        drop_cache(rel, rp)
        generated += 1
    return {"human_md_generated": generated, "human_md_failed": failed, "human_md_failures": failures}
