"""資料フォルダ全体をステージングへ変換する本体。"""
from __future__ import annotations

import contextlib
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from .. import background, substage
from ..derived_swap import _recover_interrupted_swap
from . import base, arms_state, sigs, human_refresh, conv_cache, plan
from . import build_run, build_cache, build_file


def _build_derived_into_staging(
    wd, derived, *, progress: Callable[[int, int], None] | None = None, world: str | None = None,
    only: list[tuple[Path, str]] | None = None, walk=None, on_file: Callable[[Path, str], None] | None = None,
) -> dict:
    """`wd` 配下の Office を MD 化して派生物を書き出す（毎回まるごと作り直す）。

    書き込み先は公開中ではなくステージング（`{derived}.staging`）で、作り切ってから改名 2 回で差し替える（`_publish_staging`）。
    ソース（wd）には書かない。
    per-file ループの各 rel は、原本 mtime/size と変換パイプライン署名が前回成功時と一致すれば `_conv_cache_root_for(dr)` から復元して実変換をスキップする
    （失敗＝notice へ縮退したものは対象外）。

    返値（status 表示用）: `{converted, failed, unsupported, by_ext, legacy_converted, legacy_conversion_failures,
    document_ir_generated, document_ir_failed, document_ir_failures, evidence_ir_generated, evidence_ir_failed,
    evidence_ir_failures, rag_generated, rag_failed, rag_failures, error?}`。
    - `failed`＝変換失敗、`unsupported`＝PDF/旧バイナリの未対応、`legacy_converted`＝旧形式の前段変換成功件数。
    - `legacy_conversion_failures`・`*_failures` は `[{"doc": rel, "reason": ...}]`。
    - 例外は投げない。派生先がソース配下と重なる/セットアップ失敗時は `error` を立てて何も書かずに返す（READ-ONLY source 保護）。
      1 ファイル分の変換は try/except で包み、1 件の失敗で他ファイルを止めない。
    - 失敗の知らせで公開した文書を除いて IR の失敗が 0 のときだけ `.document_ir_sig`、`evidence_ir_failed == 0` のときだけ `.evidence_ir_sig` を書く。
    - `only`（`[(原本 Path, rel)]`）を渡すと、資料フォルダを歩かずその原本だけを同じファイルごとの処理に通す（1 ファイルの再変換用）。
      このときキャッシュの剪定はしない（ステージングに書いた資料フォルダ単位の版の印は公開しない）。
    - `walk`（`scope_infer.WalkSnapshot`）を渡すと、同じ取り込みで走査済みの本体の列挙を使い、本体を歩き直さない（アーカイブの展開先だけ歩く）。
    - `on_file(原本 Path, rel)` は、対象の 1 件の派生物をステージングに書き終えるたびに呼ぶ（想定外の失敗をした文書では呼ばない）。
    """
    with contextlib.ExitStack() as stack:
        return _build_derived_staging_body(
            wd, derived, progress=progress, world=world, only=only, stack=stack, walk=walk, on_file=on_file)


def _build_derived_staging_body(
    wd, derived, *, progress: Callable[[int, int], None] | None = None, world: str | None = None,
    only: list[tuple[Path, str]] | None = None, stack: contextlib.ExitStack, walk=None,
    on_file: Callable[[Path, str], None] | None = None,
) -> dict:
    """`_build_derived_into_staging` の本体。`stack` には先読みのプールなど関数の終わりに閉じるものを積む。"""
    # ① 置き場の準備 ② 回の準備 ③ 対象の一覧と先読みの計画 ④ 1 ファイルずつの処理 ⑤ 先読みの片付けとキャッシュの剪定
    # ⑥ 版の印 ⑦ 報告
    rep = build_run._empty_report()
    dirs = _prepare_staging(wd, derived, rep)
    if dirs is None:
        return rep
    run = _start_run(*dirs, world=world, only=only, progress=progress)
    _list_targets(run, walk)
    _plan_prefetch(run, stack)
    for rp, rel in run.targets:
        unhandled = run.unhandled_failed
        build_file._process_file(run, rp, rel)
        if on_file is not None and run.unhandled_failed == unhandled:
            on_file(rp, rel)
    _close_prefetch_and_prune(run)
    _write_sig_markers(run)
    base._log.info("%s", plan._convert_summary_line(
        run.candidate_total, run.converted, run.cache_restored, run.failed, run.unsupported,
        [*run.conversion_failures, *run.legacy_conversion_failures, *run.unhandled_failures], run.document_ir_failures,
        content_cache_restored=run.content_cache_restored))
    return run.report()


def _prepare_staging(wd, derived, rep: dict) -> tuple[Path, Path, Path, Path] | None:
    """重なりを確かめ、中断した差し替えを戻し、ステージングを空にする。返値は（原本, md, rag, ir の置き場）。
    書けないときは `rep` に `error` を立てて None。"""
    wd = Path(wd).resolve()
    try:
        dr = Path(derived).resolve()
    except OSError:
        dr = Path(derived)
    if base._within(dr, wd) or base._within(wd, dr):               # 派生先が READ-ONLY source と重なる＝書かない
        rep["error"] = "derived_overlaps_source"
        return None
    published = dr                                       # 公開中の派生ディレクトリ（呼び出し側が読む場所＝md層）
    published_rag = base._sibling_layer_dir(published, "rag")
    published_ir = base._sibling_layer_dir(published, "ir")
    if any(base._within(p, wd) or base._within(wd, p) for p in (published_rag, published_ir)):
        rep["error"] = "derived_overlaps_source"
        return None
    try:
        _recover_interrupted_swap(published)             # 前回の差し替えが中断していたら戻す（3層それぞれ）
        _recover_interrupted_swap(published_rag)
        _recover_interrupted_swap(published_ir)
        dr = published.with_name(published.name + base._STAGING_SUFFIX)   # 以降 .md/.md.meta.json はここへ
        dr_rag = published_rag.with_name(published_rag.name + base._STAGING_SUFFIX)  # .rag.md/.rag_chunks.jsonl/.assets
        dr_ir = published_ir.with_name(published_ir.name + base._STAGING_SUFFIX)     # .document.json/.evidence.json/.derived.json/.ocr_route.json
        with substage.step("staging_clean", "前回の作りかけを片付けています"):
            for staging_dir in (dr, dr_rag, dr_ir):
                shutil.rmtree(staging_dir, ignore_errors=True)
                staging_dir.mkdir(parents=True, exist_ok=True)   # ビルド実施の印（失敗ファイルがあっても dir はある）
    except OSError as e:
        rep["error"] = f"derived_setup_failed:{e.__class__.__name__}"
        return None
    return wd, dr, dr_rag, dr_ir


def _start_run(wd: Path, dr: Path, dr_rag: Path, dr_ir: Path, *, world: str | None,
               only: list[tuple[Path, str]] | None, progress: Callable[[int, int], None] | None) -> build_run._BuildRun:
    """この回の設定を 1 回だけ決めて、1 回分の状態を作る。"""
    # 守ること: 遅く読み込むモジュールは、使う関数が別のモジュールへ移っても、ここで同じ順に読み込む
    from .. import arms as _arms
    from ..doc_context import storage  # noqa: F401
    from .. import evidence_ir  # noqa: F401
    from ..rag_render import api  # noqa: F401
    from .. import legacy_provenance  # noqa: F401
    from .. import md_prefetch  # noqa: F401
    from ..arms.legacy_convert import cache
    from ..arms import ooxml_arm  # noqa: F401
    run = build_run._BuildRun(wd=wd, dr=dr, dr_rag=dr_rag, dr_ir=dr_ir, world=world, only=only, progress=progress)
    run.conversion_started = time.monotonic()
    run.enabled = _arms.enabled_arms()                       # 有効アーム
    run.conv = arms_state.convertible_exts()                            # 有効アームが今 MD化できる拡張子集合
    # PNG/JPEGはOCRなしでも画像の存在・hashをEvidence化するため、常に候補に含む。
    run.candidate = base.OFFICE_EXT | base.RASTER_EVIDENCE_EXT | run.conv
    run.legacy_cache = cache.cache_root_for(run.dr)     # 旧→新変換のキャッシュ（md/ の兄弟・再ビルドをまたいで残す）
    run.conv_cache_root = conv_cache._conv_cache_root_for(run.dr)           # per-file 変換結果キャッシュ（md/ の兄弟）
    run.conv_cache_index_rebuild = not (run.conv_cache_root / conv_cache._CONV_CACHE_CONTENT_INDEX).is_file()
    run.conv_cache_pipeline_sig = conv_cache._current_conv_cache_pipeline_sig()
    return run


def _list_targets(run: build_run._BuildRun, walk) -> None:
    """処理する原本の一覧（`run.targets`）と、そのうち変換の候補の数を決め、進み具合の 0 件目を知らせる。"""
    from ... import scope_infer as si
    _also = base._archive_also_root(run.world)   # アーカイブ取り込み: この関数内の全 safe_files 呼び出しで共有

    if run.only is not None:
        run.targets = list(run.only)
    else:
        skipped: dict = {}
        listed = walk.files_for(run.wd) if walk is not None else None
        if listed is None:
            run.targets = list(si.safe_files(run.wd, also=_also, skipped=skipped))
            complete = True
        else:                                            # 本体は走査済みの列挙・アーカイブの展開先は展開後の今を歩く（`safe_files(also=)` と同じ並び）
            run.targets = list(listed)
            complete = walk.complete
            if _also is not None and Path(_also).is_dir():
                run.targets.extend(si.safe_files(_also, skipped=skipped))
        run.walk_complete = complete and not (skipped.get("unreadable_dir") or skipped.get("unreadable_file"))

    run.candidate_total = sum(1 for rp, _rel in run.targets
                              if rp.suffix.lower() in run.candidate and not human_refresh._is_skipped_original(rp, rp.suffix.lower()))
    if run.progress is not None:
        run.progress(0, run.candidate_total)


def _plan_prefetch(run: build_run._BuildRun, stack: contextlib.ExitStack) -> None:
    """重い計算の先読みと、旧形式の先変換を始める（始めたものは `stack` で閉じる）。"""
    from .. import md_prefetch
    from ..arms.legacy_convert import settings
    plan_step = substage.begin("prefetch_plan", "先読みの計画を立てています") if run.only is None else None
    workers = md_prefetch.worker_count()
    if workers > 1 and run.candidate_total > 1:
        jobs = plan._prefetch_jobs(run.targets, candidate=run.candidate, conv=run.conv, enabled=run.enabled,
                                   cache_hit=lambda rp, rel: build_cache._conv_cache_hit_only(run, rp, rel),
                                   content_key=lambda rp, rel: build_cache._content_hash(run, rp, rel),
                                   assets_root=run.dr_rag,
                                   threads=md_prefetch.plan_threads(), precheck_memo=run.precheck_memo)
        jobs = md_prefetch.dedupe_jobs(jobs)
        if len(jobs) > 1:
            workers = min(workers, len(jobs))
            base._log.info("MD化の重い計算を先読みします: %d件・ワーカー %d", len(jobs), workers)
            try:
                run.prefetch = stack.enter_context(md_prefetch.Prefetcher(jobs, workers))
            except Exception:
                base._log.warning("MD化の先読みを始められませんでした（直列で処理します）", exc_info=True)
                run.prefetch = None

    if settings.legacy_backend_name() == "libreoffice":
        from ..arms import legacy_prefetch as _legacy_prefetch
        run.legacy_prefetch = _legacy_prefetch.start(
            plan._legacy_prefetch_items(run.targets, candidate=run.candidate, conv=run.conv,
                                        cache_hit=lambda rp, rel: build_cache._conv_cache_hit_only(run, rp, rel),
                                        content_key=lambda rp, rel: build_cache._content_hash(run, rp, rel)),
            run.legacy_cache)
        if run.legacy_prefetch is not None:
            stack.enter_context(run.legacy_prefetch)
            base._log.info("旧形式の先変換を始めます: %d件", run.legacy_prefetch.planned)
    if plan_step is not None:
        plan_step.end()


def _close_prefetch_and_prune(run: build_run._BuildRun) -> None:
    """先読みを片付け、全件を通したときだけ変換結果キャッシュを剪定する。"""
    if run.prefetch is not None or run.legacy_prefetch is not None:
        with substage.step("prefetch_close", "先読みの片付けをしています"):
            if run.prefetch is not None:
                run.prefetch.close()                         # 子の終了を待ち、使われなかった素材を消す（公開前に済ませる）
            if run.legacy_prefetch is not None:
                run.legacy_prefetch.close()
    background.note_file(None)
    # per-file ループを完走したときだけ剪定する（`_conv_cache_prune` 参照）。
    # 途中死では呼ばれず、生きている rel のキャッシュは次回 sync で再利用できる。
    if run.only is None:
        with substage.step("cache_prune", "変換結果の置き場を片付けています"):
            conv_cache._conv_cache_prune(run.conv_cache_root, run.conv_cache_seen_rels)
            if run.walk_complete:                       # 旧形式の変換キャッシュは、走査を全部読めたときだけ原本の無い分を消す
                from ..arms.legacy_convert import cache
                cache.prune_cache(run.legacy_cache, {rel for _rp, rel in run.targets})


def _write_sig_markers(run: build_run._BuildRun) -> None:
    """アーム構成と、失敗が無かった層（Document IR・Evidence IR・RAG）の版の印を刻む（失敗があれば印を消す）。"""
    arms_state._write_arms_sig_marker(run.dr)                           # この派生を作った時のアーム構成を刻む（後の drift 判定用）
    # 失敗の知らせで公開した文書の IR 失敗は失敗の一覧で管理し、版の印の判定には入れない
    document_ir_blocking = sum(1 for f in run.document_ir_failures if not human_refresh._md_is_failure_notice(run.dr, f["doc"]))
    if document_ir_blocking == 0:                        # 知らせ以外の全 IR が正常に書けた時だけ IR 版マーカーを刻む
        sigs._write_document_ir_sig_marker(run.dr)
    else:
        base._remove_marker(run.dr, sigs._DOCUMENT_IR_SIG_MARKER)      # 失敗を現行値マーカーで隠さない（次回 sync が必ず drift）
    if run.evidence_ir_failed == 0:
        sigs._write_evidence_ir_sig_marker(run.dr)
    else:
        base._remove_marker(run.dr, sigs._EVIDENCE_IR_SIG_MARKER)
    if run.evidence_ir_failed == 0 and run.rag_failed == 0:
        sigs._write_rag_sig_marker(run.dr)
    else:
        base._remove_marker(run.dr, sigs._RAG_SIG_MARKER)

