"""回答本文に記載されていない資料の公開可否を確認する。"""
from ... import layer as layer_mod
from ..base import _verified_sources
from . import personal_tools
from .citations import screen_by_layer


def collect(ctx, st, env, sp, decision):
    """取得記録にだけ残った資料も、回答と同じ範囲・実在・除外の確認を通してから出典表示に使う。"""
    cit = env["citations"]
    known = {s.get("doc_id") for s in env.get("sources") or []}
    candidates = [d["doc"] for d in cit["docs"] + cit.get("read_results", []) if d["doc"] not in known]
    if not candidates:
        return
    layer = layer_mod.effective_layer(ctx.scope_meta, decision["lens"])
    paths, _ = screen_by_layer(candidates, ctx.world, layer)
    paths = personal_tools.drop_shadowed(st, {"verified": paths, "unverified": [], "mappings": []})["verified"]
    sources, _ = _verified_sources(ctx.make_sources, set(paths), ctx.world, sp)
    if sources:
        cit["extra_sources"] = sources
