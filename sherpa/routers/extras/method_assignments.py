"""調べ方の設定の公開範囲、既定の割り当てと登録時の確認結果。"""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException

from sherpa import ai_targets, chat_methods, infinity_keys, model_catalog, model_diagnostics, store

_ACTION = "admin.model.check"


def _labels(connections, templates):
    labels = {(addr, m["name"]): m["label"] for addr, conn in connections.items()
              for m in conn["models"] if m.get("audience") and m.get("label")}
    labels.update({(None, i): t["label"] for i, t in enumerate(templates)})
    return labels


def order_update(system, updates):
    """表示名を変えた場合は元の位置を保ち、新しい調べ方は末尾に置く。"""
    key = chat_methods.ORDER_KEY
    if not system.get(key) or not {"ai_registry", "chat_method_templates"}.intersection(updates):
        return {}
    after = {**system, **updates}
    before = _labels(system.get("ai_registry", {}), system.get("chat_method_templates", []))
    current = _labels(after.get("ai_registry", {}), after.get("chat_method_templates", []))
    names = set(current.values())
    added = names - set(before.values())
    renamed = {name: current[k] for k, name in before.items() if name not in names and current.get(k) in added}
    order = [renamed.get(name, name) for name in system[key] if name in names or name in renamed]
    return {key: list(dict.fromkeys([*order, *current.values()]))}


def validate_order(system, connections, req):
    labels = _labels(connections, system.get("chat_method_templates", []))
    if (not req.approved or req.chat_default or req.connections or req.templates is not None
            or len(req.method_order) != len(labels) or set(req.method_order) != set(labels.values())):
        raise HTTPException(422, "現在の調べ方を重複なく並べてください。")
    return {chat_methods.ORDER_KEY: req.method_order}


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
    if model.get("rerank"):  # 既存のモデルの確認結果を引けるよう、使うときだけ加える
        features.append("rerank")
    kind = ((system.get("ai_registry") or {}).get(addr) or {}).get("kind")
    if kind:  # 同じ URL・同名の Ollama の確認結果と分ける。種別の無い接続先の署名は変えない
        features.append(kind)
    conditions = [target, features, system.get("codex_image_input"), system.get("embed_dim")]
    if mark := infinity_keys.marks(system).get(addr):  # 鍵を入れ替えたら、前の鍵での確認結果を使わない
        conditions.append(mark)
    return hashlib.sha256(json.dumps(conditions, sort_keys=True).encode()).hexdigest()


def record(system, addr, model, ids, run, uid):
    results = {r["id"]: r["status"] for r in run["results"]}
    states = {results.get(cid, "incomplete") for cid in ids}
    status = next((v for v in ("ng", "incomplete", "skipped") if v in states),
                  "ok" if states == {"ok"} else "incomplete")
    detail = {"status": status, "run_id": run["run_id"]}
    stages = {row["id"]: row["stages"] for row in run["results"]
              if row["id"] in model_diagnostics.CHECKS and row.get("stages")}
    if stages:
        detail["stages"] = stages
    if status == "ng":
        detail["failed_ids"] = [cid for cid in ids if results.get(cid) == "ng"]
        detail["causes"] = model_diagnostics.causes(run)
    store.audit(uid, _ACTION, "connectivity", _signature(system, addr, model.model_dump()), detail=detail)


def summary(system, connections):
    labels = model_diagnostics.CHECKS
    history = {}
    for row in store.list_audit(action=_ACTION, limit=500):
        history.setdefault(row["resource_id"], row["detail"])
    checks = {}
    failures = {}
    diagnoses = {}
    steps = {}
    prior_runs = None
    for addr, conn in connections.items():
        for model in conn["models"]:
            if not (model.get("chat") or model.get("embed") or model.get("rerank")) or not history:
                continue
            try:
                signature = _signature(system, addr, model)
            except HTTPException:
                continue
            detail = history.get(signature)
            if detail:
                checks.setdefault(addr, {})[model["name"]] = detail["status"]
                if detail.get("stages"):
                    steps.setdefault(addr, {})[model["name"]] = [
                        {"label": label, "stages": detail["stages"][cid]}
                        for cid, label in labels.items() if cid in detail["stages"]]
                if detail["status"] != "ng":
                    continue
                codes = detail.get("causes")
                if codes is None:
                    if prior_runs is None:
                        prior_runs = {r["resource_id"]: model_diagnostics.causes(r["detail"])
                                  for r in store.list_audit(action="admin.ops.result", limit=30)}
                    codes = prior_runs.get(detail.get("run_id"), {})
                failed = [label for cid, label in labels.items() if cid in detail.get("failed_ids", codes)]
                if failed:
                    failures.setdefault(addr, {})[model["name"]] = failed
                if codes:
                    diagnoses.setdefault(addr, {})[model["name"]] = model_diagnostics.descriptions(codes)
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
        if target.base and (not target.model or model_catalog.codex_model_provider_key("ollama", system) != "ollama"):
            legacy = True
            if not target.model or target.model == model_catalog.hardcoded_fallback("codex", "codex"):
                pair = None
    return {"chat_default": pair, "chat_default_legacy": legacy, "checks": checks, "check_failures": failures,
            "check_diagnostics": diagnoses, "check_stages": steps,
            "suggest_standard": not saved and not system.get("codex_default_model_provider")}
