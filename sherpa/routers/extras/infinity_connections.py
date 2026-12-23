"""Infinity の接続先の検証・モデル一覧の取得と、次回の検索データ作成に向けた用途別の割り当て。

守ること: 割り当ては指定の保存だけを行い、公開中の索引と現行の検索・Ollama の設定を変えない。
"""
from __future__ import annotations

import urllib.error

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from sherpa import check_steps, infinity, infinity_checks, infinity_keys, llm_hosts, model_catalog, model_diagnostics, store
from sherpa.connectivity_base import endpoint_of

from . import base, probes

KIND = infinity_checks.KIND
ASSIGNMENTS_KEY = "ai_assignments"
_USES = {"embed": "次回の検索データ作成（埋め込み）", "rerank": "再ランキングの割り当て"}


def is_infinity(connections, addr):
    return (connections or {}).get(addr, {}).get("kind") == KIND


def refuse_unsupported(connections, addr):
    """Ollama 用の経路へ流さない。"""
    if is_infinity(connections, addr):
        raise HTTPException(422, "Infinity の接続先は、チャットと現行の検索には対応していません。")


def stored_form(connections):
    """既存の接続先の保存形を変えないよう、使っていない追加の欄を落とす。"""
    for conn in connections.values():
        if not conn["kind"]:
            del conn["kind"]
            for model in conn["models"]:
                if not model["rerank"]:
                    del model["rerank"]
    return connections


def _check_allowed(system, addr):
    try:
        llm_hosts.assert_ollama_url_allowed(addr, system_settings=system)
    except llm_hosts.SsrfBlocked:
        raise HTTPException(422, "許可されていない接続先です。接続先の許可リストにホスト名:ポートを追加してください。") from None


def check_connection(system, before, addr, kind, ollama_addresses):
    prior = before.get(addr)
    if prior is not None and prior.get("kind", "") != kind:
        raise HTTPException(422, "登録済みの接続先の種別は変更できません。削除してから登録し直してください。")
    if kind != KIND:
        return
    target = llm_hosts._canonical_host_port(addr)
    if target is None or f"{addr.partition(':')[0]}://{llm_hosts.format_host_port(*target)}".lower() != addr.lower():
        raise HTTPException(422, "Infinity の接続先は http://ホスト名:ポート の形で入力してください。")
    if prior is None:
        if llm_hosts.format_host_port(*target) in map(llm_hosts.ollama_url_fingerprint, ollama_addresses):
            raise HTTPException(422, "Ollama の接続先と同じホスト名・ポートは登録できません。")
        _check_allowed(system, addr)


def check_model(model):
    if (not model_catalog.MODEL_NAME_RE.fullmatch(model.name) or not (model.embed or model.rerank)
            or model.chat or model.image or model.external or model.audience):
        raise HTTPException(422, "Infinity のモデル名と用途を確認してください。用途は埋め込みと再ランキングだけです。")


def check_plan(system, addr, model, registered_only):
    """選んだ用途の確認項目と、確認する相手を添えた設定の写し。"""
    check_model(model)
    _check_allowed(system, addr)
    ids = [f"{KIND}.{use}" for use in _USES if getattr(model, use)]
    target = {"connection": addr, "model": model.name, "registered_only": registered_only}
    return ids, {**system, infinity_checks.TARGET: target}


def check_targets(system, uses=(), unknown=False):
    """登録済みの接続先・モデル・用途の組。`enabled` が偽なら確認しても送信しない。
    `assigned` は次回用などの指定。`in_use` は `uses`（検索データの利用先）にある組で、`unknown` のとき見つからない埋め込みは None（未確認）。
    """
    planned = {(*pair, use) for use, pair in assigned(system).items() if pair}
    used = {tuple(row[:3]) for row in uses}
    return [{"id": f"{KIND}.{use}", "connection": addr, "model": model["name"], "use": use,
             "label": f"{conn['name']} / {model['name']} / {model_diagnostics.CHECKS[f'{KIND}.{use}']}",
             "in_use": (addr, model["name"], use) in used or (None if unknown and use == "embed" else False),
             "assigned": (addr, model["name"], use) in planned, "enabled": not infinity_checks.disabled(use)}
            for addr, conn in (system.get("ai_registry") or {}).items() if conn.get("kind") == KIND
            for model in conn["models"] for use in _USES if model.get(use)]


def check_items(system, chosen):
    """選んだ (接続先, モデル, 用途) を確認項目にする。登録に無い組が 1 つでもあれば、どこへも送らない。"""
    registered = {(row["connection"], row["model"], row["use"]): row for row in check_targets(system)}
    if not registered.keys() >= set(chosen):
        raise HTTPException(422, "登録済みの接続先・モデル・用途を選び直してください。")
    checks = {item["id"]: item for item in infinity_checks.ITEMS}
    return [{**checks[row["id"]], "label": row["label"],
             "target": {"connection": row["connection"], "model": row["model"]}}
            for row in (registered[key] for key in dict.fromkeys(chosen))]


def record_checks(system, uid, run):
    """一括確認の結果を、登録した全用途に対するモデルの結果として残す。確認しなかった用途があれば成功にしない。"""
    from . import ai_registry, method_assignments
    groups = {}
    for row in run["results"]:
        groups.setdefault((row["target"]["connection"], row["target"]["model"]), []).append(row)
    targets = check_targets(system)
    for (addr, name), rows in groups.items():
        ids = [t["id"] for t in targets if (t["connection"], t["model"]) == (addr, name)]
        model = ai_registry.Model(name=name, **{cid.removeprefix(KIND + "."): True for cid in ids})
        method_assignments.record(system, addr, model, ids, {**run, "results": rows}, uid)


def list_models(uid, system, addr):
    """登録済みの接続先が公開しているモデル名。監査を書けないか、送信の直前に登録・許可・鍵が変わっていれば接続しない。"""
    _check_allowed(system, addr)
    store.audit(uid, "infinity_endpoint.models", "system_settings", None, detail={"host": endpoint_of(addr)})
    current = infinity_checks.fresh_settings()
    if current is None:
        raise HTTPException(503, "設定を読めなかったため、送信していません。時間をおいて再実行してください。")
    if (not is_infinity(current.get("ai_registry"), addr)
            or infinity_keys.marks(current).get(addr) != infinity_keys.marks(system).get(addr)):
        raise HTTPException(409, "接続先の登録か API キーが変更されたため、送信していません。再読み込みしてください。")
    _check_allowed(current, addr)
    try:
        names = infinity.list_models(infinity_keys.endpoint(current, addr), allowed_urls=[addr],
                                     timeout=probes._ENDPOINT_TEST_TIMEOUT_S)
    except infinity.InfinityError as exc:
        base._log.warning("Infinity のモデル一覧を取得できません kind=%s status=%s", exc.kind, exc.status)
        if exc.status:
            cause = urllib.error.HTTPError(addr, exc.status, "", None, None)
        else:
            cause = {"timeout": TimeoutError(), "transport": ConnectionError()}.get(exc.kind, check_steps.InvalidList())
        detail = f"{exc}。接続先を確認するか、モデル名を手入力してください。"
        return JSONResponse({"detail": detail, "stages": check_steps.model_list(cause)}, status_code=422)
    return {"ok": True, "models": sorted(filter(model_catalog.MODEL_NAME_RE.fullmatch, names)),
            "stages": check_steps.model_list()}


def assign(system, addr, name, use):
    _check_allowed(system, addr)
    choice = {"connection": addr, "model": name}
    return {ASSIGNMENTS_KEY: {**(system.get(ASSIGNMENTS_KEY) or {}), use: choice}}


def release(system, req):
    if not req.approved or req.draft or req.connection or req.model:
        raise HTTPException(422, "解除の確認と、接続先・モデルが空であることを確認してください。")
    return without(system, req.purpose.removesuffix("_reset"))


def without(system, use):
    """指定した用途の割り当てだけを外す更新。ほかの用途は維持する。"""
    rest = {k: v for k, v in (system.get(ASSIGNMENTS_KEY) or {}).items() if k != use}
    return {ASSIGNMENTS_KEY: rest or None}


def assigned(system):
    """用途ごとの [接続先, モデル]。未割り当ては None。"""
    saved = system.get(ASSIGNMENTS_KEY) or {}
    return {use: [saved[use]["connection"], saved[use]["model"]] if use in saved else None for use in _USES}


def assignment_uses(system):
    return [(*pair, use, _USES[use]) for use, pair in assigned(system).items() if pair]
