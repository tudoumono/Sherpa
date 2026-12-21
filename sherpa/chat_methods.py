"""質問ごとに選ぶ調べ方。公開された接続先とモデルの組を送信前に解決する。"""
from __future__ import annotations

import hashlib
import json

from fastapi import HTTPException

from . import ai_targets, external_send_review, keys, llm, ollama_transition, store

_UNAVAILABLE = "調べ方が変更されたか、現在は利用できません。画面を再読み込みして選び直してください。"


def endpoint_id(addr):
    if addr in ("cloud", None):
        return "cloud"
    host = llm._canonical_host_port(addr)
    if host is None:
        raise HTTPException(409, _UNAVAILABLE)
    return (addr.partition(":")[0].lower(), *host)


def _published(system, role, *, external=False):
    for addr, conn in system.get("ai_registry", {}).items():
        destination = addr
        kind = "ollama"
        if addr == "cloud":
            destination = keys.openai_key_target(system)
            if not destination:
                continue
            kind = llm.openai_endpoint_kind(system)
            if kind not in ("openai", "azure"):
                continue
        for model in conn["models"]:
            audience = model.get("audience")
            if audience != "all" and not (audience == "admin" and role == "admin"):
                continue
            if model.get("chat") is not True or not model.get("label"):
                continue
            if external and (model.get("external") is not True or audience != "all"
                             or (addr == "cloud" and model.get("external_target") != destination)):
                continue
            identity = [kind, destination, model["name"], audience, model["label"], model.get("description", ""),
                        bool(model.get("image")), system.get("openai_api_version") if addr == "cloud" else None]
            token = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            yield addr, {"id": token, "label": model["label"], "description": model.get("description", ""),
                         "model": model["name"], "provider": kind}


DEFAULT_KEY = "chat_method_default"
ORDER_KEY = "chat_method_order"


def binding(system, addr, name):
    destination = keys.openai_key_target(system) if addr == "cloud" else addr
    if not destination:
        raise HTTPException(409, _UNAVAILABLE)
    return {"connection": addr, "model": name, "destination": destination,
            "version": system.get("openai_api_version") if addr == "cloud" else None}


def is_default(system, addr, item):
    saved = system.get(DEFAULT_KEY)
    return bool(saved and saved == binding(system, addr, item["model"]))


def default_token(system, user):
    """既定の割り当ては、本人が接続先を指定していないチャットだけに適用する。"""
    if not system or DEFAULT_KEY not in system or user.get("codex_model_provider") or user.get("ollama_url"):
        return None
    for addr, item in _published(system, "user"):
        if is_default(system, addr, item):
            return item["id"]
    raise HTTPException(409, _UNAVAILABLE)


def can_search_web(system, provider):
    from .providers.codex.sandbox import _web_search_disabled_value

    return _web_search_disabled_value(True, provider, system) is None


def options(system, role, user=None):
    default = default_token(system, user or {})
    rows = [{**item, "default": item["id"] == default, "web_search": can_search_web(system, item["provider"])}
            for _, item in _published(system, role)]
    rank = {name: i for i, name in enumerate(system.get(ORDER_KEY, []))}
    return sorted(rows, key=lambda item: rank.get(item["label"], len(rank)))


def snapshot(provider, settings, system):
    """表示用に実行時の名前だけを固定し、接続先のURLや鍵を残さない。"""
    from .providers.codex.provider import CodexProvider

    if not isinstance(provider, CodexProvider):
        return None
    kind = "ollama" if provider._ollama_base_url else llm.openai_endpoint_kind(system)
    result = {"provider": kind, "model": provider.model}
    token = settings.get("method_id")
    if token:
        for _, item in _published(system, "admin"):
            if item["id"] == token and item["model"] == provider.model and kind == item["provider"]:
                result["label"] = item["label"]
                break
    return result


def check_default(system, user, personal_only, uid=None):
    """旧個人設定や組織の送信先指定で管理者専用モデルを使わない。"""
    effective, verdict = external_send_review.review_turn(user, system, personal_only=personal_only, user_id=uid)
    if verdict != external_send_review.HOLD:
        target = ai_targets.codex_target(effective, system)
        models = [m for addr, entry in system["ai_registry"].items()
                  if endpoint_id(addr) == endpoint_id(target.base) for m in entry.get("models", [])]
        if any(m["name"] == target.model and m.get("audience") == "admin" for m in models):
            raise HTTPException(403, _UNAVAILABLE)


def check_local_destination(user, system, selected=None):
    if not ollama_transition.permits(user, system, selected):
        raise HTTPException(409, ollama_transition.MESSAGE)


def _check_review(settings, system, personal_only, uid):
    _, verdict = external_send_review.review_turn(settings, system, personal_only=personal_only, user_id=uid)
    if verdict == external_send_review.LOCAL:
        raise HTTPException(403, "社内AIで継続する設定です。社内AIを使う調べ方を選び直してください。")
    if verdict != external_send_review.PASS:
        raise HTTPException(403, "外部送信の設定により、この調べ方では送信できません。")


def resolve(system, user, role, token, personal_only, uid=None):
    from .routers.extras import ai_registry

    for addr, item in _published(system, role):
        if item["id"] != token:
            continue
        check_local_destination(user, system, addr)
        cloud = addr == "cloud"
        if cloud and keys.legacy_key_blocked(user, system):
            raise HTTPException(403, keys.LEGACY_KEY_MESSAGE)
        selected = {**user, "codex_model_provider": "openai" if cloud else "ollama",
                    "ollama_url": None if cloud else addr, "method_id": token}
        try:
            updates = ai_registry.selection(system, addr, item["model"], "chat", temporary=True)
        except HTTPException:
            raise HTTPException(409, _UNAVAILABLE)
        pending = {**system, **updates}
        target = ai_targets.codex_target(selected, pending)
        if (target.base or "cloud", target.model) != (addr, item["model"]):
            raise HTTPException(409, _UNAVAILABLE)
        _check_review(selected, pending, personal_only, uid)
        return selected, pending
    raise HTTPException(409, _UNAVAILABLE)


def matches_provider(provider, user, system):
    from .providers.codex.provider import CodexProvider

    if not isinstance(provider, CodexProvider):
        return False
    target = ai_targets.codex_target(user, system)
    if (provider._ollama_base_url, provider.model) != (target.base, target.model):
        return False
    if target.base:
        return True
    destination = keys.openai_key_target(system)
    return bool(destination and destination == keys.openai_key_target(provider._system_settings or {}))


def _worker_user(uid):
    user = store.get_user(uid)
    if not user or user["status"] != "active" or user.get("must_change_password"):
        raise HTTPException(403, _UNAVAILABLE)
    return user


def check_queued_default(uid, system, settings, personal_only):
    if _worker_user(uid)["role"] != "admin":
        check_default(system, settings, personal_only, uid)


def for_worker(uid, queued, personal_only):
    user = _worker_user(uid)
    selected, system = resolve(store._read_system_settings_fresh(), store.get_settings(uid), user["role"],
                               queued["method_id"], personal_only, uid)
    # 受付時に確認が必要だった経路は、その後の個人設定の変更で外さない。
    original = {**selected, "agent": queued.get("agent")}
    _check_review(original, system, personal_only, uid)
    return selected, system
