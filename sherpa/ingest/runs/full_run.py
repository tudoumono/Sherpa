"""資料フォルダ 1 つ分の取り込みの本体（走査 → 派生・グラフ・台帳・ES を公開せずに作る → 公開の窓 → 仕上げ）。"""
from __future__ import annotations

import contextlib
import logging
import time
from pathlib import Path

from ... import corpus_docs, scope_infer, store, text_encoding, worlds; from ...es import base, partial
from .. import archive_extract, background, graph, graph_doc_mentions, ledger_step, ocr_text_sync, replace_guard, resolve_settings, resource_meter, scan_pdf_ocr_status, substage, world_neo4j; from ..derived import publish, ocr_routes
from ...store.replace_rows import ReplaceRow
from .. import es_reflect
from ..run_flags import reconcile_flags
from ..run_flags import office_flags as _office_flags
from ..source_scan import _Scan, _state_of, world_state
from . import stage_progress, summaries, es_step, ledger_rows, graph_reflect, ocr_catchup, run_state

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def run(world, *, reflect=True, created_by="admin",
        run_id=None, on_run_id=None, op: str = "sync", scan: _Scan | None = None) -> dict:
    """資料フォルダ1つ分の取り込み（台帳＋グラフ反映）を実行し、`ingest_runs` に記録して要約を返す。

    資料フォルダ単位の advisory lock で直列化する。`reflect=False` は Neo4j 反映を省く（DB 無し検証/テスト用）。
    `run_id` は呼び出し元が受付時に確保済みの `ingest_runs` 行を渡すときだけ指定する（省略時はここで確保する）。
    `on_run_id` は確保された run_id が判明した時点で呼ばれるコールバック。
    `op` は Webhook 通知の情報用途（sync/refresh/rebind/rerun）。
    `scan` は呼び出し元（`sync`）が同じ取り込みのために走査済みの結果。渡されれば冒頭で歩き直さず、MD 化前の工程もこの列挙を使う。
    """
    with store.world_lock(world):
        if run_id is not None:
            return _run_locked(world, reflect=reflect, created_by=created_by,
                               run_id=run_id, on_run_id=on_run_id, op=op, scan=scan)
        run_id = store.start_ingest_run(world, created_by=created_by)["id"]
        with replace_guard.own_row(world, run_id=run_id):   # 回を拾わない呼び出しも、この回の lock と行を持つ
            return _run_locked(world, reflect=reflect, created_by=created_by,
                               run_id=run_id, on_run_id=on_run_id, op=op, scan=scan)


def _run_locked(world, **kwargs) -> dict:
    """取り込み 1 回の本体。解決範囲の設定は始めに 1 回だけ読んで固定する（署名・グラフ・確定の記録が同じ設定を使う）。"""
    with resolve_settings.pinned(world), replace_guard.settings_pinned():
        res = _run_locked_body(world, **kwargs)
    if "_pending_finalize" not in res and str(res.get("status")).startswith("auto_published"):
        scan_pdf_ocr_status.settle(world)                    # 失敗の一覧の置き換えが済んだ後に、スキャン PDF の OCR の状態を反映する
    return res


def _run_locked_body(world, **kwargs) -> dict:
    """取り込み 1 回の本体（`_run_locked_body_impl`）を、小さな段の進み具合の書き先を外してから返す形で呼ぶ。"""
    if kwargs.get("run_id") is None:                         # 回を拾わない呼び出しは、ここで回を作る
        kwargs["run_id"] = store.start_ingest_run(world, created_by=kwargs["created_by"])["id"]
    writer_mark = stage_progress._stage_writer_mark()
    try:
        with replace_guard.held_row(world, kwargs["run_id"]) as held, scope_infer.walk_reuse_scope():
            if kwargs.get("op") != "rebind":   # 止まった付け替えが脇に残した旧派生を、この回の取り込みの前に消す
                worlds.drop_set_aside_derived(held)
            res = _run_locked_body_impl(world, replace_row=held, **kwargs)
    except BaseException:
        substage.unbind(failed=True)
        resource_meter.end()
        stage_progress._close_stage_writers(writer_mark)
        raise
    substage.unbind()
    resource_meter.end()
    stage_progress._close_stage_writers(writer_mark)
    return res


def _run_locked_body_impl(world, *, replace_row: ReplaceRow, reflect, created_by, run_id=None, on_run_id=None,
                          op: str = "sync",
                          finalize: bool = True,
                          scan: _Scan | None = None) -> dict:
    # 設計: docs/design/rag.md「全体の流れ」・docs/design/data.md「全体の取り込みの段の順と公開の窓」。`store.world_lock` 保持下で呼ぶ（`rebind` は直接呼ぶ＝`run` 経由だと再入で自己デッドロック）。
    # last_sig はこの run の中で完結させる: 公開の窓の始めで `''` へ無効化し、正しい署名の確定は成功パスの `_record` だけ。呼び出し元は lock 外で `set_world_sig` を後置き確定しない。
    # `finalize=False`: 終端 UPDATE を書かず `_pending_finalize`（例外時は `e._sherpa_ingest_run_pending`）に載せて返す。
    # 段の関数は、回をここで終えるなら終わりの戻り値（dict）、続けるなら `None` を返す。
    if on_run_id is not None:
        on_run_id(run_id)
    rs = run_state._RunState(world, replace_row, reflect, run_id, op, finalize)
    res = _stage_scan(rs, scan)
    if res is not None:
        return res
    _stage_archives(rs)
    try:
        res = _build_unpublished(rs)
        if res is not None:
            return res
        if not rs.reflect:
            return _publish_without_reflect(rs)
        return _publish_window(rs) or _stage_es_after(rs) or _stage_finalize(rs)
    finally:
        _discard_unpublished(rs)


def _build_unpublished(rs) -> dict | None:
    """公開の前に作る段。派生はステージングへ作り、グラフ・台帳・ES はそのステージングを読んで、公開しない世代・下書き・付け替え前の索引へ作る。"""
    res = _stage_derived(rs)
    if res is not None:
        return res
    stages = (_stage_graph, _stage_ledger_draft) + ((_stage_graph_write, _stage_es_build) if rs.reflect else ())
    with worlds.reading_staged_derived(rs.world) if rs.derived_staged else contextlib.nullcontext():
        for stage in stages:
            res = stage(rs)
            if res is not None:
                return res
    return None


def _discard_unpublished(rs) -> None:
    """公開しないまま回を終えるとき、作ったステージングと付け替えていない索引を捨てる（公開中には触れない）。
    グラフの書いた世代は次の書き込みが消す。"""
    if rs.derived_staged:
        rs.derived_staged = False
        publish.discard_staging(worlds.derived_md_dir(rs.world))
    held, rs.es_held = rs.es_held, None
    if held is not None:
        try:
            held.discard()
        except Exception:
            _log.warning("付け替えていない索引を捨てられませんでした（次の作り直しの前に消します）: world=%s", rs.world, exc_info=True)


def _stage_scan(rs, scan) -> dict | None:
    """① 走査。world が解決できなければ failed で終える。"""
    world = rs.world
    rs.progress("scanning")
    # 設定のハッシュは署名より先に読む（取り込みの始めに固定したスナップショットを、署名・グラフ・確定の記録が共有する）
    rs.applied_resolve_sig = resolve_settings.signature_of(world)
    # ① 走査は取り込み 1 回につき 1 回（`sync` が走査済みで、資料フォルダが同じならその結果を使う）。以降の MD 化前の工程も同じ列挙を使い回す
    wd_now = worlds.world_dir(world)
    if scan is not None and wd_now and scan.walk.root == Path(wd_now):
        state = _state_of(world, scan)
    else:
        state = world_state(world, progress=lambda n: rs.progress("scanning", done=n, total=None))
    rs.sig, rs.manifest = state
    rs.stage_state["manifest"] = rs.manifest
    scan_observation = getattr(state, "scan", None)
    if (scan_observation is not None and scan_observation.started_at
            and scan_observation.finished_at and scan_observation.elapsed_ms is not None):
        rs.stage_writer.replace_completed(
            "scanning", started_at=scan_observation.started_at,
            finished_at=scan_observation.finished_at, elapsed_ms=scan_observation.elapsed_ms)
    rs.walk = getattr(getattr(state, "scan", None), "walk", None)
    scope_infer.reuse_walk(rs.walk)     # 以降のグラフ・台帳・ES・最終の集計は、この列挙を使い回す（フォルダを歩き直さない）
    if rs.sig is None:                                      # world 未解決＝mutation 前に即 failed
        rs.flags = [{"doc": None, "action": "blocked", "reason": "world_unresolved"}]
        return rs.record("failed")
    unreadable = _unreadable_with_published(world, rs.walk.unreadable) if rs.walk is not None and rs.walk.unreadable else []
    if unreadable:                                          # 前回公開した文書を、読めないだけで無くなったものとして公開しない
        rs.flags = [{"doc": rel, "action": "blocked", "reason": "unreadable_folder"} for rel in unreadable]
        return rs.record("failed")
    return None


def _unreadable_with_published(world, unreadable: list) -> list:
    """読み切れなかったフォルダのうち、前回確定した明細（`last_manifest`）にその下の文書があるもの。明細が無く前に取り込んだ資料フォルダは全部とする。"""
    row = store.get_world(world) or {}
    published = row.get("last_manifest")
    if published is None:
        return list(unreadable) if row.get("last_sig") else []
    return [rel for rel in unreadable if any(rel == "." or doc.startswith(rel + "/") for doc in published)]


def _stage_archives(rs) -> None:
    """確かめた原本を行に確定してから、アーカイブの展開先を差分同期する。"""
    rs.replace_row = replace_guard.fix_sources(rs.replace_row, rs.sig, rs.manifest)   # 確かめた原本を行に確定してから、何かを入れ替える

    # アーカイブ（zip/tar(.gz)/tgz）は原本に書かず、展開先（`worlds.archives_dir`）を原本側のアーカイブ集合と突き合わせて差分同期する。
    # 以降のグラフ構築・台帳行は展開先を合流させるため、それらより前に展開を終える。個別の失敗は展開結果サマリへ閉じ込め、取り込み全体は止めない。
    rs.archive_errors = [] if replace_guard.skip(rs.replace_row, "archives") else archive_extract.sync_step(rs.world, row=rs.replace_row, walk=rs.walk)


def _stage_derived(rs) -> dict | None:
    """② 派生 MD（Office→決定的 MD）をステージングへ作る（公開は窓）。グラフ・台帳・ES はこのステージングを読む。"""
    world = rs.world
    rs.progress("office_md", done=0, total=None)
    rs.route_drift = ocr_routes.ocr_route_refresh_needed(worlds.derived_md_dir(world))
    try:
        drep = _build_derived(world, row=rs.replace_row, world_sig=rs.sig, progress=rs.office_progress,
                              **({"walk": rs.walk} if rs.walk is not None else {}))
    except background.StopRequested:                        # 停止要求＝1 件ごとの区切りで止まった。何も公開していない
        _log.info("停止要求により MD 化の区切りで取り込みを中断しました: world=%s", world)
        return rs.record("failed", interrupted=True)
    drep["archive_sync_errors"] = rs.archive_errors
    rs.drep = drep
    rs.stage_state["drep"] = drep
    rs.derived_staged = not drep.get("resumed") and not drep.get("error") and _staging_built(world)
    if drep.get("error"):
        # 派生生成が公開 Gate で拒否された（不完全な世代）ときは、ここで打ち切る（ステージングは残っていない）
        return rs.record("failed", extra_flags=_office_flags(drep), drep=drep)
    if background.stop_requested():                         # 何も公開していない＝次回は変換キャッシュで速く戻れる
        return rs.record("failed", interrupted=True, drep=drep)
    return None


def _staging_built(world) -> bool:
    """派生の 3 層のステージングがこの回で作られて残っているか。"""
    return all(p.is_dir() for p in publish._layer_dirs(worlds.derived_md_dir(world))[3:])


def _stage_graph(rs) -> dict | None:
    """③ グラフ構築。不可読コードなどで blocked なら failed で終える。"""
    drep = rs.drep
    # `build_world_graph` は時間がかかりうるので、入る前に段を「関係グラフを構築中」へ進める
    rs.progress("graph_build")
    with graph.mention_capture() as box:
        rs.nodes, rs.edges, rs.flags = graph_reflect.build_world_graph(rs.world)
    rs.mention_tops = box[0] if box else None
    rs.stage_state["nodes"], rs.stage_state["edges"] = len(rs.nodes), len(rs.edges)
    rs.build_report, rs.flags = graph.pop_build_report(rs.flags)

    if any(f.get("action") == "blocked" for f in rs.flags):  # blocked＝world 未解決 or 不可読コード
        # 反映も台帳書込もしない（部分グラフを確定しない）
        return rs.record("failed", extra_flags=_office_flags(drep), drep=drep)
    return None


def _stage_ledger_draft(rs) -> dict | None:
    """台帳の下書き（見せている台帳には触らない）。"""
    world, replace_row, drep = rs.world, rs.replace_row, rs.drep
    rs.rows = ledger_rows._ledger_rows_step(world, rs.sig)                    # ⑤の下書き（派生 .md ができた後・見せている台帳には触らない）
    rs.rows_known = True
    rs.stage_state["rows"] = rs.rows
    rs.ledger_done = replace_guard.skip(replace_row, "ledger")
    try:
        if not rs.ledger_done:
            ledger_step.stage_ledger_step(world, rs.rows, rs.nodes, row=replace_row, edges=rs.edges)
    except Exception as e:
        rs.pg_replace_failed(e, 0, 0, 0.0)
    if rs.reflect and background.stop_requested():          # ここまでは何も反映していない。この先のグラフの書き込みは区切りが無いので終わるまで進める（ES 索引は区切りごとに止まれる）
        return rs.record("failed", interrupted=True, drep=drep)
    return None


def _stage_graph_write(rs) -> dict | None:
    """④ グラフを公開しない世代へ小分けに書き、組んだときの言及の辞書の控えをその世代と結び付けて保存する（切り替えは窓）。書く前の失敗では旧グラフが見え続ける。"""
    world, replace_row = rs.world, rs.replace_row
    neo4j_t0 = time.monotonic()
    try:
        rs.neo4j_env = world_neo4j._env()
        loaded = replace_guard.loaded_graph(replace_row)
        if loaded is not None:
            rs.n, rs.m = loaded
        else:
            env = rs.neo4j_env
            rs.graph_draft = world_neo4j.write_world(
                rs.nodes, rs.edges, world, env["uri"], env["user"], env["pw"],
                plugin_failures=graph.plugin_failures_from_flags(rs.flags),
                unparsed_sources=graph.unparsed_sources_from_flags(rs.flags),
                **({"build_report": rs.build_report} if rs.build_report else {}))
            save = graph_doc_mentions.saver(world, rs.mention_tops)
            if save is not None:
                save(rs.graph_draft)
    except Exception as e:
        return _graph_failed(rs, e, neo4j_t0)
    rs.neo4j_duration_sec = time.monotonic() - neo4j_t0
    return None


def _graph_failed(rs, e: Exception, neo4j_t0: float) -> dict:
    """グラフの書き込み・切り替えの失敗を記録して回を終える。理由に接続先（ホスト:ポート・認証情報は含めない）と、メモリ不足なら上げる設定名を添える。"""
    target = summaries._target_of(rs.neo4j_env["uri"] if rs.neo4j_env else "")
    mem = world_neo4j.is_memory_pool_error(e)
    name = world_neo4j.MEMORY_POOL_ERROR if mem else e.__class__.__name__
    reason = f"graph_reflect_failed:{name}@{target}" + (f"（{world_neo4j.MEMORY_POOL_HINT}）" if mem else "")
    return rs.record("failed", extra_flags=[{"doc": None, "action": "blocked", "reason": reason}],
                     drep=rs.drep,
                     neo4j_summary={"error": f"{name}@{target}",
                                   **({"hint": world_neo4j.MEMORY_POOL_HINT} if mem else {}),
                                   "duration_sec": round(rs.neo4j_duration_sec + time.monotonic() - neo4j_t0, 3)})


def _stage_es_build(rs) -> dict | None:
    """⑤ ES の新しい索引か複製を作って確かめる（別名の付け替えは窓）。変わった文書だけを入れ替えるか全体を作り直すかは `es.partial.build_world` が決める。
    ES は best-effort で、作った結果の失敗は握りつぶさず窓の後で flag 化する（取り込み自体は成功扱いのまま・ES だけ前の索引のまま）。
    設計: docs/design/rag.md「ES の部分更新」
    """
    world, replace_row, sig = rs.world, rs.replace_row, rs.sig
    rs.progress("es_index", done=0, total=None)
    try:
        # `content_sig` は冒頭で確定済みの `sig` をそのまま渡す（再計算すると全木の再走査になり、ABA で PG と ES の署名が食い違う）
        rs.esr = replace_guard.indexed_es(replace_row)
        if rs.esr is None:
            rs.esr, rs.es_held = partial.build_world(world, content_sig=sig, progress=rs.es_progress, row=replace_row)
    except background.StopRequested as e:                   # 停止要求・空きの不足＝ES の区切りで止まった。何も公開していない（次回は作り直す）
        _log.info("ES 索引の区切りで取り込みを中断しました: world=%s・%s", world, str(e) or "停止要求")
        return rs.record("failed", interrupted=True, extra_flags=_office_flags(rs.drep), drep=rs.drep, stop=background.stop_record(e))
    except Exception as e:
        rs.esr = {"available": None, "error": f"{e.__class__.__name__}@{summaries._target_of(base._url())}"}
    return None


def _publish_window(rs) -> dict | None:
    """⑥ 公開の窓。① 原本と設定を 1 回確かめる ② 署名を無効にする ③ 派生を公開 ④ グラフを切り替え ⑤ 台帳を切り替え ⑥ ES の別名を付け替え ⑦ OCR の展開を積む。
    窓を閉じた後に、原本が消えた・中身が変わった文書の OCR の平文を消す（派生を公開した後に窓の段が失敗しても消す）。
    古いもの（派生の退避・グラフの古い世代・台帳の古い番号）は窓では消さず、窓を閉じた後に `_tidy_after_window` が消す。
    窓の中では原本を読まない。途中で落ちたら、入れ替えの行に残った項目と古いものの名前を次の回が受け継いで最後まで入れる。
    設計: docs/design/data.md「全体の取り込みの段の順と公開の窓」
    """
    world = rs.world
    rs.progress("finalize")
    t0 = time.monotonic()
    replace_guard.window_check(rs.replace_row)
    checked_sec = time.monotonic() - t0
    rs.window_open = True
    store.set_world_sig(world, "")
    try:
        res = _publish_derived(rs) or _stage_graph_switch(rs)
        if res is not None:
            return res
        _stage_ledger_switch(rs)
        _stage_es_publish(rs)
        _stage_ocr_enqueue(rs)
        _log.info("公開の窓を閉じました: world=%s・%.3f 秒（うち窓の始めの確かめ %.3f 秒）", world, time.monotonic() - t0, checked_sec)
        _tidy_after_window(rs)
    finally:
        if rs.derived_published:                            # 派生を公開したら、窓のこの後の段が失敗しても消す
            ocr_text_sync.drop_after_publish(world, rs.manifest)
    return None


def _tidy_after_window(rs) -> None:
    """窓を閉じた後の後片付け。① 派生の退避 ② グラフの古い世代 ③ 台帳の古い番号を消す。
    消せなかったものは行に名前と「入れ替えた」が残り、次の回が受け継いで消す。
    """
    world, row = rs.world, rs.replace_row
    t0 = time.monotonic()
    if rs.derived_published:
        try:
            publish.drop_retired(worlds.derived_md_dir(world), row=row)
        except Exception:
            _log.warning("派生の退避を消せませんでした（次の取り込みが消します）: world=%s", world, exc_info=True)
    if rs.graph_switched:
        env = rs.neo4j_env
        try:
            world_neo4j.drop_old_generations(world, env["uri"], env["user"], env["pw"], row=row)
        except Exception:
            _log.warning("グラフの古い世代を消せませんでした（次の取り込みが消します）: world=%s", world, exc_info=True)
    if rs.ledger_switched:
        ledger_step.purge_old_ledger(world, row=row)
    _log.info("公開の窓の後片付けを終えました: world=%s・%.3f 秒", world, time.monotonic() - t0)


def _publish_without_reflect(rs) -> dict:
    """`reflect=False`（DB 無し検証/テスト）の窓。派生と台帳だけを公開し、署名は確定しない（last_sig は `''` のまま）。
    Neo4j 未反映を「同期済み」とみなさず、次の `sync(reflect=True)` が再構築する。
    """
    replace_guard.window_check(rs.replace_row)
    rs.window_open = True
    store.set_world_sig(rs.world, "")
    res = _publish_derived(rs)
    if res is not None:
        return res
    written = len(rs.rows) if rs.ledger_done else ledger_step.switch_ledger_step(rs.world, len(rs.rows), row=rs.replace_row)
    _stage_ocr_enqueue(rs)
    ocr_text_sync.drop_after_publish(rs.world, rs.manifest)
    return rs.record("extracting", ledger=written, extra_flags=_office_flags(rs.drep), drep=rs.drep)


def _publish_derived(rs) -> dict | None:
    """窓の③ ステージングの派生を公開中へ差し替える。差し替えられなかった層があれば failed で終える。"""
    if not rs.derived_staged:
        return None
    rs.derived_staged = False
    publish.publish_staged(worlds.derived_md_dir(rs.world), rs.drep, row=rs.replace_row, keep_retired=rs.reflect)
    if rs.drep.get("error"):
        return rs.record("failed", extra_flags=_office_flags(rs.drep), drep=rs.drep)
    rs.derived_published = rs.reflect
    return None


def _stage_graph_switch(rs) -> dict | None:
    """窓の④ 書いた世代へ切り替える。切替前の失敗では旧グラフと旧台帳が残る。"""
    draft, rs.graph_draft = rs.graph_draft, None
    if draft is None:
        return None
    t0 = time.monotonic()
    env = rs.neo4j_env
    try:
        rs.n, rs.m = world_neo4j.switch_world(draft, env["uri"], env["user"], env["pw"], row=rs.replace_row, tidy=False)
    except Exception as e:
        return _graph_failed(rs, e, t0)
    rs.graph_switched = True
    rs.neo4j_duration_sec += time.monotonic() - t0
    return None


def _stage_ledger_switch(rs) -> None:
    """窓の⑤ 見せる番号の切り替えだけ（行は窓の前に下書き済み・古い番号の行は後片付けで消す）。"""
    if rs.ledger_done:
        rs.written = len(rs.rows)
        return
    try:
        rs.written = ledger_step.switch_ledger_step(rs.world, len(rs.rows), row=rs.replace_row, purge=False)
    except Exception as e:
        rs.pg_replace_failed(e, rs.n, rs.m, rs.neo4j_duration_sec)
    rs.ledger_switched = True


def _stage_es_publish(rs) -> None:
    """窓の⑥ 作った索引へ別名を付け替える（付け替えの失敗は ES の結果の失敗にする）。"""
    held, rs.es_held = rs.es_held, None
    if held is None:
        return
    try:
        rs.esr = held.finish()
    except Exception as e:
        rs.esr = {"available": None, "error": f"{e.__class__.__name__}@{summaries._target_of(base._url())}"}


def _stage_ocr_enqueue(rs) -> None:
    """窓の⑦ 公開した派生に対して OCR の作り直しを積む（ルートの版が変わっていれば先頭から）。"""
    from ...publication import binding
    if (binding.current(rs.world) or {}).get("status") == "building":
        return
    drep = rs.drep
    if drep.get("error") or drep.get("ocr_routes_error"):
        return
    if ocr_catchup._enqueue_ocr_refresh(rs.world, rs.sig, force=rs.route_drift):
        ocr_routes.write_ocr_route_sig_marker(worlds.derived_md_dir(rs.world))
    elif ocr_routes.ocr_enabled() and rs.sig:
        drep["ocr_enqueue_error"] = "enqueue_failed"


def _stage_es_after(rs) -> dict | None:
    """窓の後の ES の仕上げ。付け替えたら、取れなかったベクトルを足し、人向け MD の反映の印を確定する。失敗は flag 化し、行の `es` を「失敗」で残す。
    回の flags の派生の警告は、窓の中で書き足したもの（OCR の展開の失敗）も含めてここで 1 回だけ作る。"""
    rs.extra = _office_flags(rs.drep)
    world, replace_row, extra, esr = rs.world, rs.replace_row, rs.extra, rs.esr
    try:
        if esr.get("error"):                                # delete/create/bulk 失敗は error dict（未接続は warn しない）
            extra.append({"doc": None, "action": "warn", "reason": f"es_index_failed:{esr['error']}"})
        elif esr.get("available") is True:
            fill = es_step._fill_missing_vectors_step(world, replace_row.ingest_no)       # ベクトルを取れなかったチャンクを、取り込みの最後にもう一度だけ足す
            if fill:
                esr = {**esr, "vectors_filled": fill.get("filled") or 0,
                       "vectors_missing": (fill["missing"] if fill.get("missing") is not None
                                           else esr.get("vectors_missing", 0))}
            # 全再構築は human_md も作り直すので、bulk 成功時だけ `.human_md_es_sig` を確定する（RAG_ES の設定に関わらず評価）
            marker_failure = es_reflect.confirm_es_markers(world)
            if marker_failure is not None:                 # 確定の失敗は flags へ反映する（成功で覆い隠さない）
                extra.append({"doc": None, "action": "warn",
                              "reason": {"sig_marker": "human_md_es_sig_marker_confirm_failed",
                                         "meta": "human_md_es_meta_confirm_failed"}[marker_failure]})
    except background.StopRequested as e:                   # 停止要求・空きの不足＝ベクトルの足し直しの区切りで止まった
        _log.info("ES 索引の区切りで取り込みを中断しました: world=%s・%s", world, str(e) or "停止要求")
        return rs.record("failed", interrupted=True, reflected={"nodes": rs.n, "edges": rs.m}, ledger=rs.written,
                         extra_flags=extra, drep=rs.drep, stop=background.stop_record(e))
    except Exception as e:
        esr = {"available": None, "error": f"{e.__class__.__name__}@{summaries._target_of(base._url())}"}
        extra.append({"doc": None, "action": "warn",
                      "reason": f"es_index_failed:{e.__class__.__name__}@{summaries._target_of(base._url())}"})
    rs.esr = esr
    rs.stage_state["es_summary"] = es_step._es_summary(esr)
    es_reflect.keep_row_on_es_failure(world, replace_row, esr)
    return None


def _stage_finalize(rs) -> dict:
    """⑦ 仕上げ。孤児派生物の掃除と取り込み件数の集計をし、前に確定した明細との差で古い OCR の平文を消してから、成功を確定する。"""
    world, sig, manifest, extra, esr = rs.world, rs.sig, rs.manifest, rs.extra, rs.esr
    rs.progress("finalize")
    try:
        from ... import reconcile                            # 孤児派生物の自動掃除（registry が確実なときだけ）
        with substage.step("reconcile", "使われなくなった派生物を掃除しています"):
            extra += reconcile_flags(reconcile.reconcile_derivatives(reflect=rs.reflect))
    except Exception as e:
        extra.append({"doc": None, "action": "warn", "reason": f"reconcile_failed:{e.__class__.__name__}"})
    status = "auto_published_with_flags" if (rs.flags or extra) else "auto_published"
    es_summary = es_step._es_summary(esr)                           # counts の元データ（`esr` に無ければ None のまま）
    neo4j_summary = {"nodes": rs.n, "edges": rs.m, "duration_sec": round(rs.neo4j_duration_sec, 3)}
    # scan_report は run 完了＋world 確定の同一トランザクションに含めるため、`_record` を呼ぶ前に計算する。計算の失敗は best-effort（版の印だけの集計を渡す）
    confirm_doc_count = None
    scan_rep = None
    if sig is not None:
        try:
            # `expected_rels`（冒頭の manifest の rel 集合）と実集合が食い違えば `scan_rep["document_count"]` は `None` になり、更新保留になる
            with substage.step("scan_report", "取り込みの件数を数えています"):
                scan_rep = text_encoding.stamp_detect_version(corpus_docs.scan_report(world, expected_rels=frozenset(manifest)))
        except Exception:
            scan_rep = text_encoding.stamp_detect_version({})   # 版の印だけを残す＝次の更新は全体を取り込み直さず集計だけを試す
            _log.warning(
                "取り込み集計（scan_report）の計算に失敗しました（次回の更新で集計だけを試します）: "
                "world=%s", world, exc_info=True)
        # doc_count は外部公開 discovery（/ext/v1/capabilities）の事前集計値で、成功確定でだけ更新する（`None` は前回値を保持する）
        confirm_doc_count = scan_rep.get("document_count") if scan_rep is not None else None
    ocr_text_sync.drop_after_publish(world, manifest)       # 守ること: 明細を確定する前に必ず照らす（再開した回も）
    return rs.record(status, reflected={"nodes": rs.n, "edges": rs.m}, ledger=rs.written, extra_flags=extra,
                     drep=rs.drep, es_summary=es_summary, neo4j_summary=neo4j_summary,
                     confirm_sig=sig, confirm_manifest=manifest,
                     confirm_doc_count=confirm_doc_count, confirm_scan_report=scan_rep)


def _build_derived(world, *, row: ReplaceRow, world_sig: str | None = None, progress=None,
                   walk: scope_infer.WalkSnapshot | None = None) -> dict:
    """資料フォルダの Office を決定的 MD にして派生領域のステージングへ作る（公開は窓の `_publish_derived`）。未解決は no-op。`progress` は `derived.publish.build_staged` の per-file 進捗コールバック（done, total）へ転送する。
    `walk` は同じ取り込みで走査済みの本体の列挙（`derived.publish.build_staged` が歩き直さずに使う）。前の回が公開まで済ませていれば作り直さない（`resumed`）。"""
    wd = worlds.world_dir(world)
    if not wd:
        return {"converted": 0, "failed": 0, "unsupported": 0, "by_ext": {}}
    rep = replace_guard.derived_if_done(row, world) or publish.build_staged(
        wd, worlds.derived_md_dir(world), world_sig=world_sig, progress=progress, world=world,
        **({"walk": walk} if walk is not None else {}))
    replace_guard.note_derived(row, rep)
    return rep


def rerun(world, **kw) -> dict:
    """失敗/再取り込みのやり直し。資料フォルダ全体のクリーン rebuild を行う。"""
    kw.setdefault("op", "rerun")   # Webhook 通知の op（呼び出し側が明示すればそちらを優先）
    return run(world, **kw)
