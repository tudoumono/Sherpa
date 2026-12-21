"""使用モデル設定の公開範囲、既定の割り当てと登録時の確認結果。"""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException

from sherpa import ai_targets, chat_methods, model_catalog, store

_ACTION = "admin.model.check"


def assignment(system, after, req):
    previous = system.get(chat_methods.DEFAULT_KEY)
    pair = req.chat_default
    if pair:
        if not req.approved:
            raise HTTPException(422, "調べ方の変更と送信先を確認してください。")
    elif previous:
        pair = previous["connection"], previous["model"]
    else:
        return {}
    addr, name = pair
    if not any(m["name"] == name and m["chat"] and m["audience"] == "all" and m["label"]
               for m in after.get(addr, {}).get("models", [])):
        raise HTTPException(409, "既定にはチャット用で全員に公開した調べ方を指定してください。")
    if not req.chat_default:
        return {}
    updates = {chat_methods.DEFAULT_KEY: chat_methods.binding(system, addr, name)}
    chat_methods.default_token({**system, **updates, "ai_registry": after}, {})
    return updates


def _signature(system, addr, model):
    target = chat_methods.binding(system, addr, model["name"])
    features = [bool(model.get(k)) for k in ("chat", "image", "embed")]
    conditions = [target, features, system.get("codex_image_input"), system.get("embed_dim")]
    return hashlib.sha256(json.dumps(conditions, sort_keys=True).encode()).hexdigest()


def record(system, addr, model, ids, run, uid):
    results = {r["id"]: r["status"] for r in run["results"]}
    states = {results.get(cid, "incomplete") for cid in ids}
    status = next((v for v in ("ng", "incomplete", "skipped") if v in states),
                  "ok" if states == {"ok"} else "incomplete")
    store.audit(uid, _ACTION, "connectivity", _signature(system, addr, model.model_dump()),
                detail={"status": status, "run_id": run["run_id"]})


def summary(system, connections):
    history = {}
    for row in store.list_audit(action=_ACTION, limit=500):
        history.setdefault(row["resource_id"], row["detail"]["status"])
    checks = {}
    for addr, conn in connections.items():
        for model in conn["models"]:
            if not model.get("chat") or not history:
                continue
            try:
                signature = _signature(system, addr, model)
            except HTTPException:
                continue
            if signature in history:
                checks.setdefault(addr, {})[model["name"]] = history[signature]
    saved = system.get(chat_methods.DEFAULT_KEY)
    legacy = False
    if saved:
        pair = saved["connection"], saved["model"]
        try:
            if saved != chat_methods.binding(system, *pair):
                pair = None
        except HTTPException:
            pair = None
    else:
        target = ai_targets.codex_target({}, system)
        pair = target.base or "cloud", target.model
        if target.base and model_catalog.codex_model_provider_key("ollama", system) != "ollama":
            legacy = True
            if target.model == model_catalog.hardcoded_fallback("codex", "codex"):
                pair = None
    return {"chat_default": pair, "chat_default_legacy": legacy, "checks": checks,
            "suggest_standard": not saved and not system.get("codex_default_model_provider")}
