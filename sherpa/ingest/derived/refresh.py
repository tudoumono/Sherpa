"""document-ir・Evidence・rag の軽い作り直しと、原本ごとのマニフェスト。"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ... import derived_suffixes, json_io
from ...store.replace_rows import ReplaceRow
from .. import derived_numbers, derived_swap
from ..office_observation import record_figure_notes, split_drops  # noqa: F401
from . import base, arms_state, sigs, human_refresh, evidence_build, conv_cache


@derived_numbers.rewrites_layers("ir")
def refresh_document_ir(wd, derived, *, row: ReplaceRow, write_document_ir_sig_marker: bool = True,
                        world: str | None = None) -> dict:
    """IR だけの軽量再生成。`build_derived` と違い derived を全消去しない（MD／meta.json／`.arms_sig` には触れない）。

    `wd` を `scope_infer.safe_files` で歩き、原本が素の `.docx`/`.pptx`/`.xlsx`（旧形式は対象外）かつ対応する `derived/{rel}.md` が既に在る文書だけを
    `ooxml_arm._build_docx_ir`/`_build_pptx_ir`/`_build_xlsx_ir` で再構築できるかを確かめる（ファイルには書かない）。古い版が書いた `*.document.json` が残っていれば消す。
    `world` を渡すと zip/tar 展開先（`_archive_also_root`）も歩く。
    マーカー `.document_ir_sig` は資料フォルダ単位で 1 つのため、対象の OOXML 文書は全件再生成する。

    返値 `{document_ir_generated, document_ir_failed, document_ir_failures:[{doc, reason}]}`。
    全件成功のときだけ `.document_ir_sig` を更新する。`write_document_ir_sig_marker=False` のときは確定せず、
    呼び出し元が連鎖した evidence/rag（RAG_ES 有効時は ES 反映）の成功を確認してから `write_document_ir_sig_marker()` で確定する。
    1 文書ごとの想定内の失敗は個別に計上し、想定外の例外は呼び出し元（`runs.change_sync.sync`）へ伝播する。
    """
    from ... import scope_infer as si
    from ..arms import ooxml_arm
    wd = Path(wd).resolve()
    try:
        dr = Path(derived).resolve()
    except OSError:
        dr = Path(derived)
    dr_ir = base._sibling_layer_dir(dr, "ir")           # 古い `.document.json` は ir 層
    # `build_derived` と同じ重なりガード: derived がソース配下と重なる/同一だと、古い `.document.json` の一掃 unlink が
    # READ-ONLY source の削除になる。触る前に拒否する。
    if base._within(dr, wd) or base._within(wd, dr) or base._within(dr_ir, wd) or base._within(wd, dr_ir):
        return {"document_ir_generated": 0, "document_ir_failed": 0, "document_ir_failures": [],
                "error": "derived_overlaps_source"}
    derived_numbers.begin(row, "ir")
    generated = failed = 0
    failures: list[dict] = []
    for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)):
        ext = rp.suffix.lower()
        if ext not in ooxml_arm._IR_EXTS:
            continue
        if human_refresh._is_skipped_original(rp, ext):
            # 秘匿名は document_ir を持たない（`_is_sensitive_original` 参照）。stale な旧 `.md` が残っていた場合の再生成を塞ぐため明示的に除外する。
            continue
        md_path = dr / (rel + ".md")
        if not md_path.is_file():                            # MD 自体が無い（未対応/未変換）は対象外
            continue
        if human_refresh._md_is_failure_notice(dr, rel):                   # 失敗の知らせは IR を持たない（知らせのまま触れない）
            continue
        try:
            if ext == ".docx":
                ir = ooxml_arm._build_docx_ir(rp)
            elif ext == ".pptx":
                ir = ooxml_arm._build_pptx_ir(rp)
            else:
                ir = ooxml_arm._build_xlsx_ir(rp)
        except Exception as e:
            failed += 1
            failures.append({"doc": rel, "reason": f"build_failed:{e.__class__.__name__}"})
            continue
        if ir is None:
            failed += 1
            failures.append({"doc": rel, "reason": "build_failed:None"})
            continue
        generated += 1
    for doc_path in dr_ir.rglob("*.document.json"):           # 古い版が書いた document.json を一掃
        try:
            doc_path.unlink()
        except OSError:
            pass
    if failed == 0:
        if write_document_ir_sig_marker:                  # False＝呼び出し元が連鎖成功を確認後に確定する
            sigs._write_document_ir_sig_marker(dr)
    else:
        base._remove_marker(dr, sigs._DOCUMENT_IR_SIG_MARKER)
    return {"document_ir_generated": generated, "document_ir_failed": failed, "document_ir_failures": failures}


_DERIVED_MANIFEST_SUFFIX = derived_suffixes.MANIFEST
# `{rel}.derived.json` は原本ごとに、検索 consumer 側の設定（ES への RAG 反映の有無等）に関係なく常時生成する。
# マニフェスト形式のバージョン（`sidecars`/`assets` キーの構成が変わったら上げる）。現行値と一致しないマニフェスト
# （キー自体を持たない旧世代を含む）は `rag_sidecars_missing` が「欠落」として扱い、全再構築で書き直させる。
# このバージョンを上げた直後の最初の手動 sync は、全原本分の全再構築（`run()`）が 1 回だけ走る。
_DERIVED_MANIFEST_SCHEMA_VERSION = "derived-sidecar-manifest-v1"
# マニフェストが記録しうる sidecar 種別（この5種のうち実際に書かれたものだけを列挙する）。
_MANIFEST_SIDECAR_SUFFIXES = (".md", ".md.meta.json", ".evidence.json", ".rag.md", ".rag_chunks.jsonl")


def _write_derived_sidecar_manifest(dr: Path, dr_rag: Path, dr_ir: Path, rel: str, *,
                                    human_md_sig: str | None = None) -> bool:
    """`rel` について実際に生成された sidecar 集合を記録する（sidecar 欠落検知の唯一の正本）。

    `dr`/`dr_rag`/`dr_ir` は md/rag/ir 3 層の物理ルート。マニフェストは ir 層（`{rel}.derived.json`）に書き、sidecar の存在確認は
    `_LAYER_FOR_SIDECAR_SUFFIX` で層を引いて行う。候補（`_MANIFEST_SIDECAR_SUFFIXES`）のうち存在するものだけを記録する（無ければ空リスト）。
    `{rel}.assets/` があれば中身のファイル名一覧を `assets` キーへ、現行の `_DERIVED_MANIFEST_SCHEMA_VERSION` も必ず書く。
    `human_md_sig`: human_md（`OoxmlArm`・docx/xlsx）出力を今回評価したときだけ `_current_human_md_sig()` を渡し、`asset_versions.human_md` として書く
    （`.md` の有無とは独立）。None なら既存マニフェストの値を引き継ぐ。
    呼び出し元は、対象 rel の処理が正常に完了した場合にだけ呼ぶ。戻り値は書込成功なら True、失敗（OSError）なら False
    （呼び出し元はその rel を失敗として扱い公開を止める）。
    """
    roots = {"md": dr, "rag": dr_rag, "ir": dr_ir}
    present = [suffix for suffix in _MANIFEST_SIDECAR_SUFFIXES
              if (roots[base._LAYER_FOR_SIDECAR_SUFFIX[suffix]] / (rel + suffix)).is_file()]
    manifest = {"schema": _DERIVED_MANIFEST_SCHEMA_VERSION, "sidecars": present}
    try:
        asset_dir = dr_rag / (rel + ".assets")
        if asset_dir.is_dir():
            manifest["assets"] = sorted(p.name for p in asset_dir.iterdir() if p.is_file())
        if human_md_sig is not None:
            manifest["asset_versions"] = {"human_md": human_md_sig}
        else:
            old = json_io.read_json(dr_ir / (rel + _DERIVED_MANIFEST_SUFFIX), default=None)
            old_versions = old.get("asset_versions") if isinstance(old, dict) else None
            old_human_md = old_versions.get("human_md") if isinstance(old_versions, dict) else None
            if old_human_md is not None:
                manifest["asset_versions"] = {"human_md": old_human_md}
        json_io.write_text_atomic(
            dr_ir / (rel + _DERIVED_MANIFEST_SUFFIX), json.dumps(manifest, ensure_ascii=False))
        return True
    except OSError:
        base._log.warning(
            "sidecarマニフェストの書込に失敗しました（次回 sync が欠落として検知し再生成する）: %s", rel)
        return False


def rag_sidecars_missing(wd, derived, *, world: str | None = None) -> bool:
    """原本ごとの生成時マニフェスト（`_write_derived_sidecar_manifest`）を読み、そこに列挙された sidecar・asset が 1 つでも欠落していれば True。

    - `world`（アーカイブ取り込み）: 渡すと zip/tar 展開先も合流して評価する（省略時は `wd` だけ）。
    - 生成した側（`build_derived`/`refresh_evidence_ir`/`refresh_rag`）が実際に書いた sidecar の記録をそのまま照合する。
      マニフェスト自体が無い rel も欠落扱いとして、1 回だけ `runs.change_sync.sync()` の全再構築フォールバックを誘発する（自己修復）。
    - マニフェストの `schema` が現行の `_DERIVED_MANIFEST_SCHEMA_VERSION` と一致しない場合も欠落扱いとして、現行形式で書き直させる。
    Evidence 生成が恒久的に失敗し続ける原本があると毎回 True を返し、sync のたびに全再構築へフォールバックする。
    """
    from ... import scope_infer as si

    wd = Path(wd).resolve()
    dr = Path(derived)
    dr_rag = base._sibling_layer_dir(dr, "rag")
    dr_ir = base._sibling_layer_dir(dr, "ir")
    roots = {"md": dr, "rag": dr_rag, "ir": dr_ir}
    # build_derived が候補として処理しうる拡張子とだけ突き合わせる（それ以外の原本はマニフェストを持たない対象外）
    conv_exts = arms_state.convertible_exts()
    manifest_candidates = base.OFFICE_EXT | base.RASTER_EVIDENCE_EXT | conv_exts
    pdf_conv = ".pdf" in conv_exts
    for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)):
        ext = rp.suffix.lower()
        if ext not in manifest_candidates:
            continue
        if human_refresh._is_skipped_original(rp, ext):
            # 秘匿名は変換ループが MD/派生/マニフェストを作らない＝「欠落」ではなく「対象外」（`_is_sensitive_original` 参照）。
            # 塞がないと毎 sync で欠落判定→全再構築ループが続く。
            continue
        manifest = json_io.read_json(dr_ir / (rel + _DERIVED_MANIFEST_SUFFIX), default=None)
        if (not isinstance(manifest, dict)
                or manifest.get("schema") != _DERIVED_MANIFEST_SCHEMA_VERSION
                or not isinstance(manifest.get("sidecars"), list)):
            return True
        if ext == ".pdf" and (human_refresh._md_is_from_pdf_text_arm(dr, rel)
                              or (pdf_conv and not (dr / (rel + ".md")).is_file())):
            versions = manifest.get("asset_versions")
            recorded = versions.get("human_md") if isinstance(versions, dict) else None
            if recorded != sigs._current_pdf_human_md_sig():      # 人向け MD が古い形（または今の版で未評価の変換失敗）＝全再構築で作り直す
                return True
        for suffix in manifest["sidecars"]:
            if not isinstance(suffix, str):
                return True
            layer = base._LAYER_FOR_SIDECAR_SUFFIX.get(suffix)
            if layer is None or not (roots[layer] / (rel + suffix)).is_file():
                return True
        assets = manifest.get("assets")
        if assets is not None:
            if not isinstance(assets, list):
                return True
            asset_dir = dr_rag / (rel + ".assets")
            if not asset_dir.is_dir():
                return True
            for name in assets:
                if not isinstance(name, str) or not (asset_dir / name).is_file():
                    return True
    return False


@dataclass
class _RefreshCounts:
    """軽い作り直し 1 回の数え上げと失敗の一覧。"""
    generated: int = 0
    failed: int = 0
    failures: list[dict] = field(default_factory=list)
    rag_generated: int = 0
    rag_failed: int = 0
    rag_failures: list[dict] = field(default_factory=list)
    observation_failures: list[dict] = field(default_factory=list)


def _resolve_layers(wd, derived) -> tuple[Path, Path, Path, Path, bool]:
    """原本と派生の 3 層（md・rag・ir）の置き場を決める。返値の最後は、派生のどれかが原本と重なるか。"""
    wd = Path(wd).resolve()
    try:
        dr = Path(derived).resolve()
    except OSError:
        dr = Path(derived)
    dr_rag = base._sibling_layer_dir(dr, "rag")
    dr_ir = base._sibling_layer_dir(dr, "ir")
    overlaps = (base._within(dr, wd) or base._within(wd, dr)
                or base._within(dr_rag, wd) or base._within(wd, dr_rag)
                or base._within(dr_ir, wd) or base._within(wd, dr_ir))
    return wd, dr, dr_rag, dr_ir, overlaps


def _remove_unseen_ir(dr_ir: Path, seen: set[str]) -> None:
    """今回の対象に入らなかった rel の `.evidence.json`・`.context.json` を消す。"""
    for suffix in (".evidence.json", ".context.json"):
        for evidence_path in dr_ir.rglob(f"*{suffix}"):
            rel = evidence_path.relative_to(dr_ir).as_posix()[: -len(suffix)]
            if rel not in seen:
                try:
                    evidence_path.unlink()
                except OSError:
                    pass


def _remove_unseen_rag(dr_rag: Path, seen: set[str]) -> None:
    """今回の対象に入らなかった rel の `.rag.md`・`.rag_chunks.jsonl`・`.assets` を消す。"""
    for suffix in (".rag.md", ".rag_chunks.jsonl"):
        for rag_path in dr_rag.rglob(f"*{suffix}"):
            rel = rag_path.relative_to(dr_rag).as_posix()[: -len(suffix)]
            if rel not in seen:
                try:
                    rag_path.unlink()
                except OSError:
                    pass
    for asset_dir in list(dr_rag.rglob("*.assets")):
        if not asset_dir.is_dir():
            continue
        rel = asset_dir.relative_to(dr_rag).as_posix()[: -len(".assets")]
        if rel not in seen:
            shutil.rmtree(asset_dir, ignore_errors=True)


@derived_numbers.rewrites_layers("ir", "rag")
def refresh_evidence_ir(wd, derived, *, row: ReplaceRow, write_rag_sig_marker: bool = True, world: str | None = None) -> dict:
    """XLSX/DOCX/PPTX/PDF の Evidence IR を clone 済み generation 上で軽量再生成する。

    原本が素の ``.xlsx``/``.docx`` で既存 MD の provenance が ``ooxml`` の文書だけを対象にする（旧形式の一時 OOXML に誤った source hash を付けない）。
    対応原本が消えた、または担当 arm が変わった stale ``*.evidence.json`` は削除し、全件成功時だけ ``.evidence_ir_sig`` を更新する。
    `write_rag_sig_marker=False`（RAG_ES 有効時）は、生成を始める前に既存 `.rag_sig` を未確定へ戻し（削除に失敗したら `error` を返す）、
    成功時にも確定しない（呼び出し元が ES 反映の成否を確認してから確定する）。
    `world`: zip/tar 展開先（`_archive_also_root`）も歩く。
    """
    # 守ること: 遅く読み込むモジュールは、使う関数が別の関数へ移っても、ここで同じ順に読み込む
    from ... import scope_infer as si
    from ..doc_context import storage  # noqa: F401
    from .. import evidence_ir  # noqa: F401
    from ..rag_render import api  # noqa: F401
    from .. import legacy_provenance  # noqa: F401
    from ..arms.legacy_convert import cache

    wd, dr, dr_rag, dr_ir, overlaps = _resolve_layers(wd, derived)
    if overlaps:
        return {"evidence_ir_generated": 0, "evidence_ir_failed": 0, "evidence_ir_failures": [],
                "rag_generated": 0, "rag_failed": 0, "rag_failures": [], "error": "derived_overlaps_source"}
    if not write_rag_sig_marker and not sigs.drop_rag_sig_marker(dr):
        return {"evidence_ir_generated": 0, "evidence_ir_failed": 0, "evidence_ir_failures": [],
                "rag_generated": 0, "rag_failed": 0, "rag_failures": [], "error": "rag_sig_unlink_failed"}
    derived_numbers.begin(row, "ir", "rag")
    counts = _RefreshCounts()
    seen: set[str] = set()
    legacy_cache = cache.cache_root_for(dr)
    drop_cache = conv_cache._conv_cache_dropper(wd, dr)
    for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)):
        if rp.suffix.lower() not in base.EVIDENCE_EXT:
            continue
        ext = rp.suffix.lower()
        if human_refresh._is_skipped_original(rp, ext):
            # 秘匿名は evidence_ir/rag を持たない（`_is_sensitive_original` 参照）。PDF は image-only で `.md` 欠落だけでは対象外にならない経路があるため、
            # 明示的に塞がないと秘匿本文が `.evidence.json`/`.rag.md` へ平文で書き出される。
            continue
        wanted, source_failure_notice = _evidence_refresh_wanted(dr, dr_ir, rel, ext, seen)
        if not wanted:
            continue
        seen.add(rel)
        rel_ok = _refresh_one_evidence(
            counts, rp, rel, ext, source_failure_notice, dr=dr, dr_rag=dr_rag, dr_ir=dr_ir,
            legacy_cache=legacy_cache)
        # この rel の処理が正常に完了した時だけ、実際に書かれた sidecar をマニフェスト化する。
        # マニフェスト自体の書込に失敗した場合も rag_failed へ計上し、`.rag_sig` マーカーの確定を防ぐ。
        if rel_ok and not _write_derived_sidecar_manifest(dr, dr_rag, dr_ir, rel):
            counts.rag_failed += 1
            counts.rag_failures.append({"doc": rel, "reason": "manifest_write_failed"})
        elif rel_ok:
            drop_cache(rel, rp)

    _remove_unseen_ir(dr_ir, seen)
    _remove_unseen_rag(dr_rag, seen)
    if counts.failed == 0:
        sigs._write_evidence_ir_sig_marker(dr)
    else:
        base._remove_marker(dr, sigs._EVIDENCE_IR_SIG_MARKER)
    if counts.failed == 0 and counts.rag_failed == 0:
        if write_rag_sig_marker:
            sigs._write_rag_sig_marker(dr)
    else:
        base._remove_marker(dr, sigs._RAG_SIG_MARKER)
    return {"evidence_ir_generated": counts.generated, "evidence_ir_failed": counts.failed,
            "evidence_ir_failures": counts.failures,
            "rag_generated": counts.rag_generated, "rag_failed": counts.rag_failed, "rag_failures": counts.rag_failures,
            "observation_failures": counts.observation_failures}


def _evidence_refresh_wanted(dr: Path, dr_ir: Path, rel: str, ext: str, seen: set[str]) -> tuple[bool, bool]:
    """この rel の Evidence IR を作り直すか。返値は（作り直すか, 失敗の知らせを作り直す原本か）。"""
    md_path = dr / (rel + ".md")
    meta = json_io.read_json(dr / (rel + ".md.meta.json"), default=None)
    source_failure_notice = evidence_build._is_source_failure_notice(meta)
    if evidence_build.failure_notice_reason(meta) is not None and not source_failure_notice:
        seen.add(rel)                                    # 他の種類の失敗の知らせ（サイズ超過など）は今の知らせを保つ（原本を読み直さない）
        return False, source_failure_notice
    if ext == ".pdf":
        # image-only PDF は旧 MD が空でも Evidence/RAG を正本画像と構造から再生成する。
        # full generation で parse failure notice へ縮退済みなら、backend の現在値に左右されず notice chain を現行 schema へ再生成する。
        if not source_failure_notice and not arms_state.pdf_available():
            return False, source_failure_notice
    elif ext in base.RASTER_EVIDENCE_EXT:
        if not md_path.is_file() or not isinstance(meta, dict) or meta.get("arm") != "raster":
            return False, source_failure_notice
    elif ext in base.LEGACY_OFFICE_EXT:
        if not md_path.is_file() or not isinstance(meta, dict) or meta.get("arm") not in {"ooxml", "legacy"}:
            return False, source_failure_notice
    elif md_path.is_file():
        if not isinstance(meta, dict) or (meta.get("arm") != "ooxml" and not source_failure_notice):
            return False, source_failure_notice
    else:
        # 空/image-only な正常 OOXML は `.md` を持たない場合がある。`.md` の有無だけで対象外とせず、
        # 生成時マニフェストが以前 `.evidence.json` を記録していれば regeneration 対象にする。
        prior_manifest = json_io.read_json(dr_ir / (rel + _DERIVED_MANIFEST_SUFFIX), default=None)
        prior_sidecars = prior_manifest.get("sidecars") if isinstance(prior_manifest, dict) else None
        if not (isinstance(prior_sidecars, list) and ".evidence.json" in prior_sidecars):
            return False, source_failure_notice
    return True, source_failure_notice


def _refresh_one_evidence(counts: _RefreshCounts, rp: Path, rel: str, ext: str, source_failure_notice: bool, *,
                          dr: Path, dr_rag: Path, dr_ir: Path, legacy_cache) -> bool:
    """1 ファイルの Evidence IR と RAG 表現を作り直す。両方書けたら True。"""
    from .. import evidence_ir
    from .. import legacy_provenance
    from ..arms.legacy_convert import cache, convert
    actual = rp
    conversion = None
    rel_ok = True
    try:
        if source_failure_notice:
            extracted = evidence_build._build_source_failure_evidence(
                rp, detail=evidence_build._source_failure_detail(dr_ir / (rel + ".evidence.json")))
        elif ext in convert.LEGACY_EXT_MAP:
            materialized = cache.ensure_ooxml(rp, rel, legacy_cache)
            if materialized is None:
                backend_ready = ext in convert.legacy_exts()
                extracted = legacy_provenance.build_unavailable_evidence(
                    rp,
                    status="failed" if backend_ready else "unsupported",
                    reason_code="legacy_conversion_failed" if backend_ready else "legacy_backend_unavailable",
                )
            else:
                actual, notes = materialized
                conversion = legacy_provenance.build(rp, actual, notes)
                extracted = evidence_build._extract_canonical_evidence(
                    rp, extraction_path=actual, consume_legacy=True, legacy_conversion=conversion)
        else:
            extracted = evidence_build._extract_canonical_evidence(
                rp, extraction_path=actual, consume_legacy=True, legacy_conversion=conversion)
        evidence_ir.write_json_atomic(dr_ir / (rel + ".evidence.json"), extracted)
        counts.generated += 1
    except OSError:
        counts.failed += 1
        counts.failures.append({"doc": rel, "reason": "write_failed"})
        rel_ok = False
    except Exception as exc:
        counts.failed += 1
        counts.failures.append({"doc": rel, "reason": f"build_failed:{exc.__class__.__name__}"})
        rel_ok = False
    else:
        rel_ok = _render_refreshed_rag(counts, rp, rel, actual, extracted, dr=dr, dr_rag=dr_rag, dr_ir=dr_ir)
    return rel_ok


def _render_refreshed_rag(counts: _RefreshCounts, rp: Path, rel: str, actual: Path, extracted, *,
                          dr: Path, dr_rag: Path, dr_ir: Path) -> bool:
    """作り直した Evidence から RAG 表現（rag.md・rag_chunks・context・assets）を書く。書けたら True。"""
    from ..doc_context import storage
    from ..rag_render import api
    try:
        asset_dir = dr_rag / (rel + ".assets")
        shutil.rmtree(asset_dir, ignore_errors=True)
        evidence_build._extract_evidence_assets(rp, actual, extracted, asset_dir, rel)
        drops: dict = {}
        observation_set, figure_texts = evidence_build.build_observation_inputs(extracted, rel, asset_dir, drops)
        rendered = api.render(
            extracted, source_name=rel, observation_set=observation_set, figure_texts=figure_texts)
        json_io.write_text_atomic(
            dr_rag / (rel + ".rag.md"), evidence_build._stamp_rule_only_rag_markdown(rendered.markdown))
        api.write_chunks_atomic(dr_rag / (rel + ".rag_chunks.jsonl"), rendered.chunks)
        storage.write_json_atomic(dr_ir / (rel + ".context.json"), rendered.context, extracted)
        counts.observation_failures.extend(
            {"doc": rel, "reason": r} for r in record_figure_notes(dr, rel, {}, drops, refresh=True))
        counts.rag_generated += 1
    except OSError:
        counts.rag_failed += 1
        counts.rag_failures.append({"doc": rel, "reason": "write_failed"})
        return False
    except Exception as exc:
        counts.rag_failed += 1
        counts.rag_failures.append({"doc": rel, "reason": f"render_failed:{exc.__class__.__name__}"})
        return False
    return True


@derived_numbers.rewrites_layers("rag")
def refresh_rag(wd, derived, *, row: ReplaceRow, write_rag_sig_marker: bool = True, world: str | None = None) -> dict:
    """既存 Evidence 世代と同じ原本から pipe-free な Markdown/chunk/assets を再生成する。

    `write_rag_sig_marker=False` の契約は `refresh_evidence_ir` と同じ。
    zip/tar 展開先（`_archive_also_root`）も `sources` に合流する（省くと `source_path is None` 判定が展開先由来の `rel` を `failed` へ誤計上する）。
    """
    # 守ること: 遅く読み込むモジュールは、使う関数が別の関数へ移っても、ここで同じ順に読み込む
    from ... import scope_infer as si
    from ..doc_context import storage  # noqa: F401
    from .. import evidence_ir  # noqa: F401
    from ..rag_render import api  # noqa: F401
    from .. import legacy_provenance  # noqa: F401
    from ..arms.legacy_convert import cache

    wd, dr, dr_rag, dr_ir, overlaps = _resolve_layers(wd, derived)
    if overlaps:
        return {"rag_generated": 0, "rag_failed": 0, "rag_failures": [], "error": "derived_overlaps_source"}
    if not write_rag_sig_marker and not sigs.drop_rag_sig_marker(dr):
        return {"rag_generated": 0, "rag_failed": 0, "rag_failures": [], "error": "rag_sig_unlink_failed"}
    derived_numbers.begin(row, "rag")
    _StagedRag.clear_left(dr_rag)
    sources = {rel: rp for rp, rel in si.safe_files(wd, also=base._archive_also_root(world)) if rp.suffix.lower() in base.EVIDENCE_EXT}
    counts = _RefreshCounts()
    seen: set[str] = set()
    legacy_cache = cache.cache_root_for(dr)
    drop_cache = conv_cache._conv_cache_dropper(wd, dr)
    for evidence_path in sorted(dr_ir.rglob("*.evidence.json")):
        rel = evidence_path.relative_to(dr_ir).as_posix()[: -len(".evidence.json")]
        source_path = sources.get(rel)
        if source_path is None:
            counts.failed += 1
            counts.failures.append({"doc": rel, "reason": "source_missing"})
            continue
        if human_refresh._is_skipped_original(source_path, source_path.suffix.lower()):
            # 秘匿名は rag を持たない（`_is_sensitive_original` 参照）。`seen` へ加えず、下の cleanup ループで既存の生成物を削除させる。
            continue
        seen.add(rel)
        if evidence_build.failure_notice_reason(json_io.read_json(dr / (rel + ".md.meta.json"), default=None)) is not None \
                and not evidence_build._is_source_failure_notice(json_io.read_json(dr / (rel + ".md.meta.json"), default=None)):
            continue                                         # 他の種類の失敗の知らせ（サイズ超過など）は今の知らせを保つ（原本を読み直さない）
        rel_ok = _rebuild_rag_one(counts, evidence_path, rel, source_path, dr=dr, dr_rag=dr_rag, dr_ir=dr_ir,
                                  legacy_cache=legacy_cache)
        # この rel の処理が正常に完了した時だけ、実際に書かれた sidecar をマニフェスト化する。
        # マニフェスト自体の書込に失敗した場合も failed へ計上し、`.rag_sig` マーカーの確定を防ぐ。
        if rel_ok and not _write_derived_sidecar_manifest(dr, dr_rag, dr_ir, rel):
            counts.failed += 1
            counts.failures.append({"doc": rel, "reason": "manifest_write_failed"})
        elif rel_ok:
            drop_cache(rel, source_path)
    _remove_unseen_rag(dr_rag, seen)
    if counts.failed == 0:
        if write_rag_sig_marker:
            sigs._write_rag_sig_marker(dr)
    else:
        base._remove_marker(dr, sigs._RAG_SIG_MARKER)
    return {"rag_generated": counts.generated, "rag_failed": counts.failed, "rag_failures": counts.failures,
            "observation_failures": counts.observation_failures}


_RAG_STAGING_DIR = ".rag-staging"   # 資料フォルダの派生の置き場の直下。1 文書の RAG 表現を用意する一時の置き場


class _StagedRag:
    """1 文書の RAG 表現（付属の画像の置き場・チャンク・context・rag.md）を、見える名前を変えずに一時の置き場へ用意し、そろってから見える名前へ移す。
    守ること: 一時の置き場は層（md／rag／ir）の外で、層と同じファイルシステムに置く。
    """

    def __init__(self, dr_rag: Path, dr_ir: Path, rel: str):
        self.root = dr_rag.parent / _RAG_STAGING_DIR / f"{os.getpid()}-{uuid.uuid4().hex}"
        self.places = {"assets": dr_rag / (rel + ".assets"), "chunks": dr_rag / (rel + ".rag_chunks.jsonl"),
                       "context": dr_ir / (rel + ".context.json"), "rag": dr_rag / (rel + ".rag.md")}
        self.staged = {k: self.root / k for k in self.places}
        self.retired = self.root / "assets.old"

    def prepare(self, rendered, ir, *, write_context: bool) -> None:
        """用意: 新しい中身を一時の名前へ fsync まで書く（付属の画像は呼び出し元が `staged["assets"]` に作る）。見える名前のファイルは変えない。"""
        from ..doc_context import storage
        from ..rag_render import api
        json_io.write_text_atomic_durable(self.staged["rag"], evidence_build._stamp_rule_only_rag_markdown(rendered.markdown))
        api.write_chunks_atomic(self.staged["chunks"], rendered.chunks)
        if write_context:
            json_io.write_bytes_atomic(self.staged["context"], storage.to_gzip_bytes(rendered.context, ir), durable=True)

    def commit(self) -> None:
        """確定: 付属の画像の置き場 → チャンク → context → rag.md の順に見える名前へ移す。
        守ること: rag.md は最後に移す。付属の画像の置き場を移せなければ前の置き場を戻してから OSError を伝える。移す先のフォルダは無ければ作る。
        """
        assets, new_assets = self.places["assets"], self.staged["assets"]
        if assets.exists():
            assets.rename(self.retired)
        try:
            if new_assets.exists():
                assets.parent.mkdir(parents=True, exist_ok=True)
                new_assets.rename(assets)
        except OSError:
            if self.retired.exists():
                self.retired.rename(assets)
            raise
        shutil.rmtree(self.retired, ignore_errors=True)
        for key in ("chunks", "context", "rag"):
            if self.staged[key].exists():
                self.places[key].parent.mkdir(parents=True, exist_ok=True)
                os.replace(self.staged[key], self.places[key])

    @staticmethod
    def clear_left(dr_rag: Path) -> None:
        """前の回が途中で終わって残した一時の置き場を全部消す（消せなければ警告だけで進む）。
        守ること: `store.world_lock` の中で、作り直しを始める前に呼ぶ。"""
        root = dr_rag.parent / _RAG_STAGING_DIR
        try:
            derived_swap._remove_path(root)
        except OSError:
            base._log.warning("RAG 表現の一時の置き場を消せませんでした: %s", root, exc_info=True)

    def discard(self) -> None:
        """一時の置き場を残ったものごと消す。"""
        try:
            derived_swap._remove_path(self.root)
        except OSError:
            base._log.warning("RAG 表現の一時の置き場を消せませんでした: %s", self.root, exc_info=True)


def _rebuild_rag_one(counts: _RefreshCounts, evidence_path: Path, rel: str, source_path: Path, *,
                     dr: Path, dr_rag: Path, dr_ir: Path, legacy_cache) -> bool:
    """1 ファイルの RAG 表現を、同じ原本から組み直した Evidence で書き直す。書けたら True。
    新しい中身は `_StagedRag` で一時の置き場に用意してから見える名前へ移す（用意の途中の失敗では見える名前のファイルを変えない）。"""
    from ..doc_context import storage
    from .. import evidence_ir
    from ..rag_render import api
    from .. import legacy_provenance
    from ..arms.legacy_convert import cache, convert
    rel_ok = True
    staged = _StagedRag(dr_rag, dr_ir, rel)
    try:
        # 巨大な Evidence JSON の全量 read/json.loads を避け、同じ原本と固定 parser から再構築する
        # （`evidence_sig` が一致する時だけ worker から呼ばれるため、既存 Evidence と決定的に等価）。
        actual = source_path
        conversion = None
        meta = json_io.read_json(dr / (rel + ".md.meta.json"), default=None)
        if evidence_build._is_source_failure_notice(meta):
            # Evidence sig は一致済みで RAG renderer だけが drift した経路。巨大な通常 Evidence は原本から再構築し、
            # この source-level notice は小さい既存 IR を正本として読む。
            ir = evidence_ir.read_json_file(evidence_path)
        elif source_path.suffix.lower() in convert.LEGACY_EXT_MAP:
            materialized = cache.ensure_ooxml(source_path, rel, legacy_cache)
            if materialized is None:
                backend_ready = source_path.suffix.lower() in convert.legacy_exts()
                ir = legacy_provenance.build_unavailable_evidence(
                    source_path,
                    status="failed" if backend_ready else "unsupported",
                    reason_code="legacy_conversion_failed" if backend_ready else "legacy_backend_unavailable",
                )
            else:
                actual, notes = materialized
                conversion = legacy_provenance.build(source_path, actual, notes)
                ir = evidence_build._extract_canonical_evidence(
                    source_path, extraction_path=actual, consume_legacy=True, legacy_conversion=conversion)
        else:
            ir = evidence_build._extract_canonical_evidence(
                source_path, extraction_path=actual, consume_legacy=True, legacy_conversion=conversion)
        asset_dir = staged.staged["assets"]
        observation_set = figure_texts = None
        drops: dict = {}
        if actual.suffix.lower() not in base.LEGACY_OFFICE_EXT:
            evidence_build._extract_evidence_assets(source_path, actual, ir, asset_dir, rel)
            observation_set, figure_texts = evidence_build.build_observation_inputs(ir, rel, asset_dir, drops)
        context_path = dr_ir / (rel + ".context.json")
        saved_context = storage.load_current(context_path, ir, source_name=rel)   # 同じ Evidence なら作り直さず読む
        rendered = api.render(
            ir, source_name=rel, observation_set=observation_set, figure_texts=figure_texts,
            context=saved_context)
        staged.prepare(rendered, ir, write_context=saved_context is None)
        staged.commit()
        counts.observation_failures.extend(
            {"doc": rel, "reason": r} for r in record_figure_notes(dr, rel, {}, drops, refresh=True))
        counts.generated += 1
    except OSError:
        counts.failed += 1
        counts.failures.append({"doc": rel, "reason": "write_failed"})
        rel_ok = False
    except (ValueError, KeyError, TypeError) as exc:
        counts.failed += 1
        counts.failures.append({"doc": rel, "reason": f"render_failed:{exc.__class__.__name__}"})
        rel_ok = False
    finally:
        staged.discard()
    return rel_ok
