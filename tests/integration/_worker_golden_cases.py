"""`_worker_golden.py` が流すケースの一覧（1 ケース＝期待値 1 ファイル）。test_ 接頭辞でないので収集されない。

各ケースは `ctx` を受け取り、準備（記録しない）をしてから `ctx.capture(取り込みの操作)` の結果を返す。
守ること: 外の名前（`store`・`world_neo4j`・偽の ES・`background` など）だけを操作する。`worker` の中の名前は触らない。
"""
from __future__ import annotations

import contextlib
import os
import urllib.error
from unittest import mock

from _worker_golden import FIXED_MTIME_NS, Ctx, touch_text
from tests._ingest_stubs import sync_offline

CASES: dict = {}
DOCX = "設計/受注手順書.docx"
_BULK_WRITES = ("POST", "PUT", "DELETE")


def case(fn):
    CASES[fn.__name__] = fn
    return fn


def _http500(method, path):
    return urllib.error.HTTPError(path, 500, "fault injection", {}, None)


def _fail_bulk_http(method, path):
    return _http500(method, path) if "/_bulk" in path else None


def _es_stage_write(path: str) -> bool:
    """ES の段が公開中の索引の外へ書く要求（全体の作り直しの bulk・部分更新の複製）。"""
    return "/_bulk" in path or "/_clone/" in path


def _fail_es_stage_http(method, path):
    return _http500(method, path) if _es_stage_write(path) else None


def _fail_es_stage_exception(method, path):
    return RuntimeError("es fault injection") if _es_stage_write(path) else None


def _fail_all_writes(method, path):
    return _http500(method, path) if method in _BULK_WRITES else None


def _prep(ctx: Ctx) -> None:
    ctx.make_world()
    ctx.register()


def _edit_source(ctx: Ctx) -> None:
    p = ctx.root / "ソース" / "ORDCALC.cbl"
    touch_text(p, p.read_text(encoding="utf-8") + "      * 改修\n")


def _sync(ctx: Ctx, **kw):
    return lambda: sync_offline(ctx.world, **kw)


def _dmd(ctx: Ctx):
    from sherpa import worlds
    return worlds.derived_md_dir(ctx.world)


def _bump(path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + ";simulated-version-bump", encoding="utf-8")


def _failing_register(ctx: Ctx) -> None:
    """変換の入口の上限を小さくして取り込み、失敗の一覧に文書が残る状態にする。"""
    from sherpa import store
    from sherpa.ingest.derived import guards
    ctx.make_world()
    with mock.patch.object(guards, "_OFFICE_FILE_CAP_BYTES", 20_000):
        ctx.register()
    assert DOCX in {r["rel"] for r in store.list_failed_docs(ctx.world)}


def _start_run(ctx: Ctx) -> int:
    from sherpa import store
    return store.start_ingest_run(ctx.world, created_by="admin")["id"]


# ---- a: 初回の取り込み ---------------------------------------------------------------------------

@case
def a_first_ingest(ctx):
    from sherpa import worlds
    ctx.make_world()
    return ctx.capture(lambda: worlds.register(ctx.world, str(ctx.root.resolve())))


@case
def a2_run_without_reflect(ctx):
    from sherpa import store
    from sherpa.ingest.runs import full_run
    ctx.make_world()
    store.upsert_world(ctx.world, str(ctx.root.resolve()), label=None, storage_mode="external_reference")
    return ctx.capture(lambda: full_run.run(ctx.world, reflect=False))


# ---- b: 変更なしの更新 ---------------------------------------------------------------------------

@case
def b_sync_unchanged(ctx):
    _prep(ctx)
    return ctx.capture(_sync(ctx))


@case
def b2_sync_unchanged_es_repair(ctx):
    _prep(ctx)
    ctx.es.reset_state()
    return ctx.capture(_sync(ctx))


@case
def b3_sync_unchanged_graph_repair(ctx):
    _prep(ctx)
    ctx.neo.forget(ctx.world)
    return ctx.capture(_sync(ctx))


@case
def b4_sync_force(ctx):
    _prep(ctx)
    return ctx.capture(_sync(ctx, force=True))


# ---- c・d: 変えた・足した・消した更新 --------------------------------------------------------------

@case
def c_sync_one_file_changed(ctx):
    _prep(ctx)
    _edit_source(ctx)
    return ctx.capture(_sync(ctx))


@case
def c2_sync_one_file_added(ctx):
    _prep(ctx)
    touch_text(ctx.root / "ソース" / "ORDLOG.cbl", "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. ORDLOG.\n"
               "       PROCEDURE DIVISION.\n           STOP RUN.\n")
    return ctx.capture(_sync(ctx))


@case
def d_sync_one_file_removed(ctx):
    _prep(ctx)
    (ctx.root / "ソース" / "ORDREC.cpy").unlink()
    return ctx.capture(_sync(ctx))


# ---- e: 軽い作り直し --------------------------------------------------------------------------------

@case
def e1_refresh_rag_drift(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".rag_sig")
    return ctx.capture(_sync(ctx))


@case
def e2_refresh_document_ir_drift(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".document_ir_sig")
    return ctx.capture(_sync(ctx))


@case
def e3_refresh_evidence_ir_drift(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".evidence_ir_sig")
    return ctx.capture(_sync(ctx))


@case
def e4_refresh_human_md_drift(ctx):
    import json
    _prep(ctx)
    for p in sorted((_dmd(ctx).parent / "ir").rglob("*.derived.json")):
        m = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(m.get("asset_versions"), dict) and "human_md" in m["asset_versions"]:
            m["asset_versions"]["human_md"] = "stale"
            p.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    return ctx.capture(_sync(ctx))


@case
def e5_refresh_sidecar_missing(ctx):
    from sherpa import worlds
    _prep(ctx)
    next(iter(sorted(worlds.derived_rag_dir(ctx.world).rglob("*.rag.md")))).unlink()
    return ctx.capture(_sync(ctx))


@case
def e6_refresh_rag_drift_es_failing(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".rag_sig")
    ctx.es.fail = _fail_bulk_http
    return ctx.capture(_sync(ctx))


# ---- f: 1 ファイルの変換し直し ---------------------------------------------------------------------

def _reconvert(ctx: Ctx, rel: str = DOCX):
    from sherpa.ingest.runs import reconvert_one
    return lambda: reconvert_one.reconvert(ctx.world, rel, run_id=_start_run(ctx))


@case
def f1_reconvert_ok(ctx):
    _failing_register(ctx)
    return ctx.capture(_reconvert(ctx))


@case
def f2_reconvert_not_failed(ctx):
    _prep(ctx)
    return ctx.capture(_reconvert(ctx))


@case
def f3_reconvert_still_failing(ctx):
    from sherpa.ingest.derived import guards
    _failing_register(ctx)
    with mock.patch.object(guards, "_OFFICE_FILE_CAP_BYTES", 20_000):
        return ctx.capture(_reconvert(ctx))


@case
def f4_reconvert_source_changed(ctx):
    _failing_register(ctx)
    p = ctx.root / DOCX
    os.utime(p, ns=(FIXED_MTIME_NS + 500 * 10 ** 9,) * 2)
    return ctx.capture(_reconvert(ctx))


@case
def f5_reconvert_es_failed(ctx):
    _failing_register(ctx)
    ctx.es.fail = _fail_bulk_http
    return ctx.capture(_reconvert(ctx))


# ---- g: rerun ----------------------------------------------------------------------------------------

@case
def g_rerun(ctx):
    from sherpa.ingest.runs import full_run
    _prep(ctx)
    return ctx.capture(lambda: full_run.rerun(ctx.world))


# ---- h: 失敗 -----------------------------------------------------------------------------------------

@case
def h1_fail_graph_load(ctx):
    _prep(ctx)
    _edit_source(ctx)
    from concurrent.futures import ThreadPoolExecutor

    ctx.neo.fail_load = RuntimeError("neo4j fault injection")
    submit = ThreadPoolExecutor.submit

    def immediate(pool, *args, **kwargs):
        job = submit(pool, *args, **kwargs)
        job.result(timeout=5)
        return job

    # このケースでは索引着手前にグラフの失敗が確定する順序に固定する。
    with mock.patch.object(ThreadPoolExecutor, "submit", immediate):
        return ctx.capture(_sync(ctx))


@case
def h2_fail_es_http(ctx):
    _prep(ctx)
    _edit_source(ctx)
    ctx.es.fail = _fail_es_stage_http
    return ctx.capture(_sync(ctx))


@case
def h3_fail_es_exception(ctx):
    _prep(ctx)
    _edit_source(ctx)
    ctx.es.fail = _fail_es_stage_exception
    return ctx.capture(_sync(ctx))


@case
def h4_fail_ledger_switch(ctx):
    from sherpa import store
    _prep(ctx)
    _edit_source(ctx)

    def boom(world, **_kw):
        raise RuntimeError("duplicate key value violates unique constraint (fault injection)")

    with mock.patch.object(store, "switch_ledger", boom):
        return ctx.capture(_sync(ctx))


# ---- i: 止める要求 -----------------------------------------------------------------------------------

def _stop_run(ctx: Ctx, action, *, hook=None):
    from sherpa.ingest import background
    background.bind_run(99)
    if hook is not None:
        ctx.es.hooks.append(hook)
    else:
        background.request_stop()
    return ctx.capture(action)


@case
def i1_stop_before_derive(ctx):
    _prep(ctx)
    _edit_source(ctx)
    return _stop_run(ctx, _sync(ctx))


@case
def i2_stop_in_es_index(ctx):
    from sherpa.ingest import background
    _prep(ctx)
    _edit_source(ctx)
    return _stop_run(ctx, _sync(ctx), hook=(lambda m, p: m == "PUT", background.request_stop))


@case
def i3_stop_in_unchanged_es_repair(ctx):
    from sherpa.ingest import background
    from sherpa.ingest.runs import change_sync
    from sherpa.publication import state
    _prep(ctx)
    state.ensure(ctx.world)
    ctx.es.reset_state()
    return _stop_run(ctx, lambda: change_sync.sync(ctx.world, run_id=_start_run(ctx)),
                     hook=(lambda m, p: m == "PUT", background.request_stop))


# ---- j: LLM 成形・規則版の作り直し -------------------------------------------------------------------

@contextlib.contextmanager
def _llm_render(ctx: Ctx, *, cfg, changed):
    from sherpa.ingest import llm_render
    result = llm_render.RunResult()
    result.changed_rels = list(changed)

    def prepare(world, settings=None):
        ctx.rec.add("llm_render.prepare", world=world, enabled=cfg is not None)
        return cfg

    def run_world_pass(world, *, settings=None, should_stop=None, cfg=None, row=None):
        ctx.rec.add("llm_render.run_world_pass", world=world, cfg=cfg, has_row=row is not None)
        return result

    with mock.patch.object(llm_render, "prepare", prepare), mock.patch.object(llm_render, "run_world_pass", run_world_pass):
        yield


def _llm_pass(ctx: Ctx):
    from sherpa.ingest.runs import rag_rewrite
    return lambda: rag_rewrite.llm_render_pass(ctx.world)


@case
def j1_llm_render_pass_changed(ctx):
    _prep(ctx)
    with _llm_render(ctx, cfg={"provider": "fake"}, changed=["設計/受注一覧.xlsx"]):
        return ctx.capture(_llm_pass(ctx))


@case
def j2_llm_render_pass_disabled(ctx):
    _prep(ctx)
    with _llm_render(ctx, cfg=None, changed=[]):
        return ctx.capture(_llm_pass(ctx))


@case
def j3_llm_render_pass_reindex_failed(ctx):
    _prep(ctx)
    ctx.es.fail = _fail_all_writes
    with _llm_render(ctx, cfg={"provider": "fake"}, changed=["設計/受注一覧.xlsx"]):
        return ctx.capture(_llm_pass(ctx))


def _regenerate(ctx: Ctx, world=None):
    from sherpa.ingest.runs import rag_rewrite
    return lambda: rag_rewrite.regenerate_rag_rule_only(world or ctx.world, run_id=_start_run(ctx))


@case
def j4_regenerate_rule_only_ok(ctx):
    _prep(ctx)
    return ctx.capture(_regenerate(ctx))


@case
def j5_regenerate_rule_only_es_failed(ctx):
    _prep(ctx)
    ctx.es.fail = _fail_all_writes
    return ctx.capture(_regenerate(ctx))


@case
def j6_regenerate_rule_only_unavailable(ctx):
    _prep(ctx)
    return ctx.capture(_regenerate(ctx, world="golden_no_such_world"))


# ---- l: 小さな公開関数 --------------------------------------------------------------------------------

@case
def l_small_public_functions(ctx):
    from sherpa.ingest.runs import graph_reflect, stage_progress, failed_list
    _failing_register(ctx)

    def act():
        graph = graph_reflect.build_world_graph(ctx.world)
        return {"stage_labels": dict(stage_progress.STAGE_LABELS),
                "failed_files_from_table": failed_list.failed_files_from_table(ctx.world),
                "seed_failed_docs_once": failed_list.seed_failed_docs_once(ctx.world),
                "build_world_graph": {"nodes": len(graph[0]), "edges": len(graph[1]), "flags": graph[2]}}

    return ctx.capture(act)



# ---- k: 受付で確保した run を渡した更新 ----------------------------------------------------------------

def _sync_accepted(ctx: Ctx, **kw):
    """受付のときと同じく run の行を先に確保してから同期本体へ渡す（全体の取り込みを経由しない終わり方でも、この行が締められる）。"""
    return lambda: sync_offline(ctx.world, run_id=_start_run(ctx), op="refresh",
                               on_run_id=lambda r: ctx.rec.add("on_run_id", run_id=r), **kw)


@case
def k1_accepted_sync_unchanged(ctx):
    _prep(ctx)
    return ctx.capture(_sync_accepted(ctx))


@case
def k2_accepted_sync_unchanged_es_repair(ctx):
    _prep(ctx)
    ctx.es.reset_state()
    return ctx.capture(_sync_accepted(ctx))


@case
def k3_accepted_sync_unchanged_es_repair_failing(ctx):
    _prep(ctx)
    ctx.es.reset_state()
    ctx.es.fail = _fail_bulk_http
    return ctx.capture(_sync_accepted(ctx))


@case
def k4_accepted_sync_unchanged_graph_repair(ctx):
    _prep(ctx)
    ctx.neo.forget(ctx.world)
    return ctx.capture(_sync_accepted(ctx))


@case
def k5_accepted_sync_unchanged_graph_repair_failing(ctx):
    _prep(ctx)
    ctx.neo.forget(ctx.world)
    ctx.neo.fail_load = RuntimeError("neo4j fault injection")
    return ctx.capture(_sync_accepted(ctx))


@case
def k6_accepted_sync_rag_drift(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".rag_sig")
    return ctx.capture(_sync_accepted(ctx))


@case
def k7_accepted_sync_rag_drift_es_failing(ctx):
    _prep(ctx)
    _bump(_dmd(ctx) / ".rag_sig")
    ctx.es.fail = _fail_bulk_http
    return ctx.capture(_sync_accepted(ctx))


@case
def k8_accepted_sync_one_file_changed(ctx):
    _prep(ctx)
    _edit_source(ctx)
    return ctx.capture(_sync_accepted(ctx))


@case
def k9_accepted_sync_world_unresolved(ctx):
    import shutil
    _prep(ctx)
    shutil.rmtree(ctx.root)
    return ctx.capture(_sync_accepted(ctx))
