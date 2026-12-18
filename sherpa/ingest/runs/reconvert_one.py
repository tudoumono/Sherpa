"""失敗した資料を 1 ファイルだけ変換し直し、グラフと ES へ反映する。"""
from __future__ import annotations

import logging
from pathlib import Path

from ... import store, webhooks, worlds
from .. import background, ocr_text_sync, replace_guard, source_guard, resolve_settings; from ..derived import publish
from ...store import replace_rows
from ...store.replace_rows import ReplaceRow
from ..failed_docs_derive import failed_doc_reasons as _failed_doc_reasons
from . import es_step, stage_progress, failed_list, ledger_rows, graph_reflect

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def reconvert(world: str, rel: str, *, run_id: int) -> dict:
    """失敗した資料を 1 ファイルだけ変換し直し、グラフと ES へ反映する（「再変換」の背景本体）。

    資料フォルダの署名・`last_manifest`・ほかの文書の派生と ES の切れ端には触れない。`run_id` は受付時に確保済みの `ingest_runs` 行。
    """
    with store.world_lock(world), resolve_settings.pinned(world), replace_guard.settings_pinned(), replace_guard.held_row(world, run_id, doc=rel) as row:
        try:
            return _reconvert_locked(world, rel, run_id=run_id, replace_row=row)
        finally:
            publish.discard_staging(worlds.derived_md_dir(world))


def _source_matches_manifest(row: dict, wd, rp: Path, rel: str) -> bool:
    """原本が、署名を確定した更新のときの明細（`last_manifest` の mtime・ctime・大きさ）のままか。

    アーカイブの中の資料は、更新のときに展開した写しを読むので確かめない。
    """
    try:
        rp.resolve().relative_to(Path(wd).resolve())
    except ValueError:
        return True
    want = (row.get("last_manifest") or {}).get(rel)
    try:
        st = rp.stat()
    except OSError:
        return False
    return want is not None and list(want) == [st.st_mtime_ns, st.st_ctime_ns, st.st_size]


class _ReconvertRun:
    """再変換 1 回の状態（段の時間・失敗の旗・段をまたぐ値）と、その記録（進み具合・終端・失敗での終わり）。"""

    def __init__(self, world: str, rel: str, run_id: int, replace_row: ReplaceRow):
        self.world = world
        self.rel = rel
        self.run_id = run_id
        self.replace_row = replace_row
        self.flags: list = []
        self.clock = stage_progress.StageClock(world, run_id, what="再変換", extra={"rel": rel})
        self.wd = None
        self.sig = None
        self.dmd = None
        self.rp = None
        self.published = None

    def progress(self, stage):
        self.clock.enter(stage)

    def finish(self, status, *, published=None, es=None, nothing_swapped=False, stop_reason=None) -> dict:
        world, rel, run_id, flags = self.world, self.rel, self.run_id, self.flags
        self.progress(None)
        snap = {"op": "reconvert", "rel": rel, "flags": flags, "stage_timings": self.clock.timings}
        if stop_reason:
            snap["stop_reason"] = stop_reason
        if es is not None:
            snap["es"] = es
        rec = replace_guard.finish_run(world, run_id, status=status, replaces_all=False, nothing_swapped=nothing_swapped,
                                       extraction_snapshot=snap, published_snapshot=published, source_doc_ids=[rel])
        try:
            webhooks.notify_run_terminal(world, run_id, "reconvert", status)
        except Exception:
            _log.warning("Webhook 通知の起動に失敗しました（再変換自体は継続）: world=%s", world, exc_info=True)
        return {"world": world, "rel": rel, "status": status, "flags": flags, "run": rec}

    def stopped(self, exc, *, published=None):
        """空きの不足で止まった（その文書の行は残す）。"""
        stop = background.stop_record(exc)
        self.flags.extend(stop["flags"])
        return self.finish("failed", published=published, stop_reason=stop["stop_reason"])

    def blocked(self, reason, *, published=None, swapped=False):
        self.flags.append({"doc": self.rel, "action": "blocked", "reason": reason})
        return self.finish("failed", published=published, nothing_swapped=not swapped)


def _reconvert_locked(world: str, rel: str, *, run_id: int, replace_row: ReplaceRow) -> dict:
    """`reconvert` の本体（`store.world_lock` 保持中に呼ぶ）。
    設計: docs/design/rag.md「失敗した資料のやり直し」
    ① 公開中の派生がいまの署名の世代か確かめる（違えば全体の更新に任せる）
    ② 失敗の一覧にある rel か確かめ、その rel の変換のキャッシュを消し、全体の作り直しと同じファイルごとの処理で変換する
    ③ 変換に失敗した（変換されなかった・未対応を含む）ら公開中・グラフ・ES はそのままで、失敗の一覧の行を更新して終わる
    ④ 成功したらこの文書の行へ原本を確定してから、公開中の派生のその rel の分を置き換える（失敗ならここで止める）
    ⑤ 資料フォルダ全体のグラフを作り直し、目録と名前の台帳のその行を同じトランザクションで直す（失敗ならここで止める）
    ⑥ ES のその文書の切れ端だけを入れ替える（空きが足りなければ止めた理由を残して止める） ⑦ 失敗の一覧から外す
    段の関数は、ここで終えるなら終わりの戻り値（dict）、続けるなら `None` を返す。
    """
    rc = _ReconvertRun(world, rel, run_id, replace_row)
    rc.progress("office_md")
    for stage in (_check_before_start, _convert, _publish_and_reflect):
        res = stage(rc)
        if res is not None:
            return res
    return _index_and_finish(rc)


def _check_before_start(rc) -> dict | None:
    """① 始める前の確かめ（世代・設定・原本・失敗の一覧・前の差し替えの途中状態）。"""
    world, rel, replace_row = rc.world, rc.rel, rc.replace_row
    row = store.get_world(world)
    rc.wd = wd = worlds.world_dir(world)
    if not row or not wd:
        return rc.blocked("world_unresolved")
    rc.sig = sig = row.get("last_sig")
    rc.dmd = dmd = worlds.derived_md_dir(world)
    # ① 署名が無効・設定が未反映・公開中の派生が別の世代なら、1 ファイルだけを差し替えない
    if not sig or resolve_settings.pending(row) or publish.published_world_sig(dmd) != sig:
        return rc.blocked("reconvert_needs_full_run")
    from ... import documents
    rc.rp = rp = documents.resolve(rel, world)
    if rp is None:
        return rc.blocked("reconvert_source_missing")
    if not publish.is_conversion_target(rp):
        return rc.blocked("reconvert_not_target")
    if not _source_matches_manifest(row, wd, rp, rel):          # 前の更新の後に原本が変わっていれば全体の更新に任せる
        return rc.blocked("reconvert_needs_full_run")
    try:
        failed_list._seed_failed_docs_locked(world)
        failed_list._settle_notice_markers(world, sig)
    except Exception:
        _log.warning("失敗の一覧の初回の記録・印の確定に失敗しました（再変換は継続）: world=%s", world, exc_info=True)
    if rel not in {r["rel"] for r in store.list_failed_docs(world)} and not replace_guard.left_by_stop(replace_row, rc.run_id, rel):      # 失敗の一覧にある資料か、止まった入れ直しの行が残る資料だけをやり直す
        return rc.blocked("reconvert_not_failed")
    try:
        if publish.restore_reconvert_backups(rc.dmd, rel, row=replace_row):  # 前の差し替えが途中で止まっていれば、前の状態へ戻してから始める
            _log.warning("前の再変換の差し替えの控えから戻しました: world=%s", world)
    except OSError as e:
        return rc.blocked(f"reconvert_restore_failed:{e.__class__.__name__}")
    return None


def _convert(rc) -> dict | None:
    """② 変換。失敗なら ③ 失敗の一覧の行を更新して終える。"""
    world, rel, replace_row, dmd = rc.world, rc.rel, rc.replace_row, rc.dmd
    if not publish.drop_conversion_cache(dmd, rel, row=replace_row):
        return rc.blocked("reconvert_cache_drop_failed")
    rep = source_guard.derive_one(rc.wd, dmd, rc.rp, rel, row=replace_row, world=world)
    reason = (_failed_doc_reasons(rep).get(rel) or rep.get("error")
              or (None if rep.get("converted") else ("unsupported" if rep.get("unsupported")
                                                      else "reconvert_not_converted")))
    if reason:
        # ③ 変換の失敗
        publish.discard_staging(dmd)
        store.record_failed_doc(world, rel, reason)
        return rc.blocked("reconvert_conversion_failed")
    return None


def _publish_and_reflect(rc) -> dict | None:
    """④ 公開中の派生と台帳（入れ替えに入る前に、この文書の行へ原本を確定する。中身が変わっていれば OCR の平文を消す）→ ⑤ グラフと台帳。"""
    world, rel, dmd = rc.world, rc.rel, rc.dmd
    rc.replace_row = replace_row = replace_guard.fix_sources_from_last(rc.replace_row, targets=replace_rows.ITEMS_DOC)
    try:
        publish.publish_one(dmd, rel, row=replace_row)
    except OSError as e:
        return rc.blocked(f"reconvert_publish_failed:{e.__class__.__name__}", swapped=True)
    ocr_text_sync.drop_outdated_quietly(world, rels=[rel])
    # ⑤ グラフと台帳
    rc.progress("graph_build")
    try:
        n, m = graph_reflect._reflect_graph_after_rag_rewrite(world, row=replace_row, graph_out=(graph := []))
    except Exception as e:
        _log.warning("再変換のグラフの反映に失敗しました: world=%s", world, exc_info=True)
        return rc.blocked(f"reconvert_graph_failed:{e.__class__.__name__}", swapped=True)
    try:
        ledger_rows._fix_ledger_row(world, rc.wd, rc.rp, rel, rc.sig, graph, row=replace_row)
    except Exception as e:
        _log.warning("再変換の台帳の行を直せませんでした: world=%s", world, exc_info=True)
        return rc.blocked(f"reconvert_ledger_failed:{e.__class__.__name__}", swapped=True)
    rc.published = {"nodes": n, "edges": m}
    return None


def _index_and_finish(rc) -> dict:
    """⑥ ES のその文書の切れ端だけを入れ替える → ⑦ 失敗の一覧から外して終える。"""
    world, rel, published = rc.world, rc.rel, rc.published
    # ⑥ ES
    rc.progress("es_index")
    try:
        es, es_err = es_step.replace_docs(world, [(rel, rc.rp)], row=rc.replace_row, content_sig=rc.sig, what="再変換")
    except background.LowDiskStop as e:
        return rc.stopped(e, published=published)
    if es_err is not None:
        return rc.blocked(f"reconvert_es_failed:{es_err}", published=published, swapped=True)
    # ⑦ 直った
    rc.progress("finalize")
    store.remove_failed_doc(world, rel)
    return rc.finish("auto_published_with_flags" if rc.flags else "auto_published", published=published, es=es)
