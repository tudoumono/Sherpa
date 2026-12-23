"""管理操作から既存の取り込み・検索経路を使う。"""
from __future__ import annotations

import shutil

from fastapi import HTTPException

from sherpa import embed_config, es_publish, scope_sel, store, worlds
from sherpa.es import indices, missing_vectors
from sherpa.ingest import source_guard, world_neo4j, world_neo4j_meta
from sherpa.store import failed_docs

from . import binding, cache, storage
from .models import changed, existing, settings  # noqa: F401


def _size(world):
    root = worlds.derived_dir(world)
    cached = storage.size(worlds.semantic_dir(world))
    size = storage.size(root) - cached + (indices.store_bytes(world) or 0)
    return size, cached


def capacity(world, data):
    with binding.select(world, data["live"]):
        root = worlds.derived_dir(world).resolve()
        while not root.exists():
            root = root.parent
        free = shutil.disk_usage(root).free
        size, cached = _size(world)
    return {"free_bytes": free, "required_bytes": max(64 << 20, size * 2 + cached),
            "shared_bytes": cache.shared_bytes(world, data) if data.get("standby") else 0}


def _integrity(world, slot, row):
    issues = []
    if not row or not row.get("last_sig") or row["last_sig"] != slot.get("sig"):
        issues.append("取り込みの記録と原本の印が一致しません。")
    meta, failed = indices._index_meta_read(world)
    if failed or not meta or meta.get("content_sig") != slot.get("sig"):
        issues.append("検索索引を確認できません。")
    elif meta.get("doc_count") != indices.count(world):
        issues.append("索引の断片数が一致しません。")
    else:
        ec = embed_config.cfg(probe=False, index_dim=meta.get("dim"))
        if not ec or not es_publish.embed_feature_matches(ec, meta):
            issues.append("埋め込みモデル・次元・接続先を確認してください。")
    env = world_neo4j._env()
    marks = source_guard._marks_value(world)
    graph_issue = world_neo4j_meta.check_graph_counts(world, env["uri"], env["user"], env["pw"], marks)
    if graph_issue:
        issues.append("グラフの構築状態を確認してください。")
    return issues, graph_issue == "era_mismatch"


def inspect_slot(world, slot):
    cfg = slot["settings"]
    metrics = slot.get("metrics", {})
    info = {k: cfg.get(k) for k in ("provider", "model", "dimensions")}
    info.update(documents=0, errors=0, missing=metrics.get("vectors_missing", 0),
                reused=metrics.get("reused", 0), embedded=metrics.get("embedded", 0),
                details={}, blocked=[], status=slot["status"], bytes=0, cache_bytes=0)
    try:
        if slot["slot"] == "B":
            storage.check_schema(world)
        with binding.select(world, slot):
            row = store.get_world(world) or {}
            failures = failed_docs.summarize_failed_docs(world, 50)
            info.update(documents=row.get("last_doc_count") or 0, errors=failures["total"],
                        details={"読み取り失敗": failures["head"], "処理": slot.get("action", "既存データ")})
            info["bytes"], info["cache_bytes"] = _size(world)
            if slot["status"] == "ready":
                info["blocked"], info["graph_format_mismatch"] = _integrity(world, slot, row)
                count = missing_vectors.count_missing_vectors(world)
                if count is None:
                    info["blocked"].append("ベクトル未作成件数を確認できません。")
                else:
                    info["missing"] = count
    except Exception:
        info["blocked"] = ["検索基盤との接続または整合性を確認できません。"]
    return info


def check_index_space(world, live, slot):
    with binding.select(world, live):
        current = indices.store_bytes(world)
    with binding.select(world, slot):
        existing = indices.store_bytes(world)
    free = indices._es_free_bytes()
    if current is None or existing is None or free is None:
        raise HTTPException(503, "検索索引の容量と空きを確認できません。")
    old_dim = live["settings"].get("dimensions")
    new_dim = slot["settings"]["dimensions"]
    scale = max(1, new_dim / old_dim) if old_dim else 1
    need = es_publish.space_need(max(existing, int(current * scale)))
    if free < need:
        raise HTTPException(507, f"検索索引の空き容量が約{(need - free) / 2**30:.2f} GB 不足しています。")


def preflight(world, slot, actor, live):
    with binding.select(world, slot):
        ec = embed_config.cfg()
        if not ec or not ec.get("dim"):
            raise HTTPException(409, "埋め込みモデルを使用できません。接続先を確認してください。")
        slot["settings"]["dimensions"] = ec["dim"]
    check_index_space(world, live, slot)
    verify_target(world, slot, actor, False)  # これから作るので、前の索引とは照合しない


def build(world, slot, action, actor):
    from sherpa.ingest.runs import full_run

    if slot["slot"] == "B":
        storage.prepare(world)
        storage.check_schema(world)
    slot["action"] = action
    with binding.select(world, slot):
        result = full_run.run(world, created_by=actor, op="refresh")
        if not result.get("status", "").startswith("auto_published"):
            raise HTTPException(409, "構築が完了しませんでした。処理状況を確認してください。")
        metrics = ((result.get("run") or {}).get("extraction_snapshot") or {}).get("es") or {}
        slot["metrics"] = {k: metrics.get(k) or 0 for k in ("embedded", "reused", "vectors_missing")}
        if metrics.get("error"):
            raise HTTPException(409, "検索索引の作成に失敗しました。")


def delete(world, slot):
    with binding.select(world, slot):
        storage.discard(world)


def search(world, slot, query):
    from sherpa.es import search as lookup

    with binding.bind(world, slot):
        rows, reason = lookup.search(world, query, scope_paths=scope_sel.ALL)
        if reason:
            raise HTTPException(503, "検索を完了できませんでした。索引と埋め込み先を確認してください。")
        return [{"path": r["doc_id"], "text": (r.get("text") or "")[:500], "line": r.get("line")}
                for r in rows]


def verify_target(world, slot, actor, built=True):
    """埋め込み先の応答を確かめる。`built` なら、Infinity のモデルが索引を作ったときと同じかも照合する。"""
    from sherpa import embeddings
    from sherpa.es import embed_keep

    with binding.select(world, slot):
        cfg = embed_config.cfg(probe=False, index_dim=slot["settings"]["dimensions"])
        check = bool(built and cfg and cfg["provider"] == "infinity")
        texts, ec = embed_keep.with_refs("接続確認", cfg) if check else (["接続確認"], cfg)
        vectors = cfg and embeddings.embed(texts, ec, user_id=actor, world=world, deadline_s=12)
        if not vectors or len(vectors[0]) != cfg["dim"]:
            raise HTTPException(409, "切り替え先の埋め込みモデルの応答を確認できません。")
        if check:
            meta, _failed = indices._index_meta_read(world)
            if not embed_keep.refs_match((meta or {}).get("embed_refs"), vectors[1:]):
                raise HTTPException(409, "切り替え先の埋め込みモデルが、検索データの作成時と同じか確認できません。検索データを作り直してください。")
