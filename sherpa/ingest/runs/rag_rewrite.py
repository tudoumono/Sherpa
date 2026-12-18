"""rag が世代を変えずに書き換わった後の ES への載せ直し（LLM 成形の反映・規則版への作り直し）。"""
from __future__ import annotations

import logging

from ... import store, worlds
from .. import replace_guard, resolve_settings; from ..derived import sigs, refresh
from ...store import replace_rows
from ...store.replace_rows import ReplaceRow
from . import es_step, graph_reflect

# MD 変換（取り込み進行ログ）は専用ログ（sherpa.ingest.convert）へまとめる（`sherpa/log_setup.py`・`derived/base.py` と同じ系統）
_log = logging.getLogger("sherpa.ingest.convert")


def _reindex_after_rag_rewrite(world: str, *, row: ReplaceRow, rels=None) -> bool:
    """rag.md が世代を変えずに書き換わった（LLM 成形の反映・規則版への一掃）後、ES へ載せ直す。

    `store.world_lock` 区間の中で、`_refresh_derived_representations` の holdback 分岐と同じ順序（`.rag_sig` を先に落とし、
    `index_world_with_human_md_holdback` の bulk 成功でだけ確定）で行う。RAG_ES が無効なら ES には触れず成功扱いにする。
    グラフ反映は RAG_ES の有無に関わらず常に行う。書き換えた文書 `rels` が分かっていれば、その文書の言及だけを差し替える（`graph_reflect.reflect_rewritten`）。
    """
    wrow = store.get_world(world)
    sig = wrow.get("last_sig") if wrow else None
    if not sig:
        return False
    dmd = worlds.derived_md_dir(world)
    with store.world_lock(world):
        # 解決範囲の設定がまだ反映されていない（保存後の全件の取り込み待ち）なら、グラフだけを今の設定で作り直さない
        # （署名・台帳・ES は旧い設定のまま＝グラフだけが先に進むと食い違う）。全件の取り込みに任せる。
        if resolve_settings.pending(store.get_world(world)):
            _log.info("解決範囲の設定が未反映のため、LLM 成形後のグラフの反映を見送ります（次の取り込みで反映）: world=%s", world)
        else:
            graph_reflect.reflect_rewritten(world, rels, row=row)
        if not sigs.drop_rag_sig_marker(dmd):
            _log.warning(
                "LLM 成形反映後、`.rag_sig` の無効化に失敗しました（ES 再索引を見送ります）: world=%s",
                world)
            return False
        esr = es_step.index_world_with_human_md_holdback(world, content_sig=sig, row=row)
        ok = esr.get("available") is True and not esr.get("error")
        if ok:
            sigs.write_rag_sig_marker(dmd)
        else:
            _log.warning(
                "LLM 成形反映後の ES 再索引に失敗しました（次回 sync の自己修復に委ねます）: world=%s",
                world)
        return ok


def llm_render_pass(world: str, *, should_stop=None) -> None:
    """`sync()` が登録した LLM 成形の1回分（取り込みワーカーが run の後に呼ぶ）。`should_stop()` が真になったら次の文書へ進まず止める。

    ① `llm_render.prepare` が None なら行を作らず終わる ② `begin_rewrite` の行を持つ（同じ資料フォルダに行が残っていれば見送る）
    ③ `run_world_pass` がファイル書込までを行い、書き換わった rel があれば ES への反映（`_reindex_after_rag_rewrite`）まで行う ④ 成功なら自分の行だけを消す。
    個々のファイル書込は `store.world_lock` を取らない（LLM 呼び出しで長時間になるため。書込自体は `write_text_atomic` で原子的）。
    """
    from .. import llm_render, llm_rewrite_failure
    cfg = llm_render.prepare(world)
    if cfg is None:
        return
    with replace_guard.settings_pinned(), replace_rows.begin_rewrite(world, lambda: replace_guard.rewrite_settings(world)) as row:
        row = replace_guard.checked(row)
        if row is None:
            _log.info("入れ替えの行が残っているため LLM 成形を見送ります（「更新」で続きから入れ替えます）: world=%s", world)
            return
        result = llm_render.run_world_pass(world, cfg=cfg, row=row, should_stop=should_stop)
        if result.changed_rels and not _reindex_after_rag_rewrite(world, row=row, rels=result.changed_rels):
            llm_rewrite_failure.fail_reindex(world, row=row)
        else:
            replace_rows.settle_pending(row, world)
        replace_guard.drop_own(row)


def regenerate_rag_rule_only(world: str, *, run_id: int) -> dict:
    """当該資料フォルダの LLM 成形キャッシュを一掃し、rag.md を規則版へ作り直す（管理者の明示操作「規則版で再生成」）。

    `derived.refresh.refresh_rag`（Evidence IR から決定的に再生成する経路）を呼び直し、書込時に必ず `生成手段: 規則` が刻まれる（`_stamp_rule_only_rag_markdown`）。
    原本は走査せず、前回取り込んだ署名と一覧を行に確定してから書き換える。`store.world_lock` はここで1区間として確保する。トグルが ON のままなら次の背景パスが再び LLM 成形を試みうる。
    """
    from .. import llm_render
    wd = worlds.world_dir(world)
    dmd = worlds.derived_md_dir(world)
    if not wd or not dmd.exists():
        return {"status": "unavailable"}
    llm_render.clear_cache(world)
    with replace_guard.settings_pinned(), replace_guard.row_or_scratch(world, replace_guard.row_for_run(world, run_id)) as row:
        with store.world_lock(world):
            row = replace_guard.fix_sources_from_last(row, targets=("rag", "graph", "es"))
            result = refresh.refresh_rag(wd, dmd, row=row, write_rag_sig_marker=False, world=world)
        if result.get("error") or result.get("rag_failed", 0):
            _log.warning(
                "規則版への再生成が一部失敗しました: world=%s detail=%s", world, result)
            return {"status": "partial_failure", **result}
        es_ok = _reindex_after_rag_rewrite(world, row=row)
        if es_ok:
            replace_rows.settle_pending(row, world)
    return {"status": "ok" if es_ok else "es_reindex_failed", **result}
