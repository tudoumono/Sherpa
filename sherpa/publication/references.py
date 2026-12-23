"""構築に使った接続先と登録モデルが管理画面で失われないようにする。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager

from fastapi import HTTPException

from sherpa import keys, llm_hosts, model_catalog, store

from . import state
from .models import _BUILD_KEYS

_CLOUD = {"cloud_provider", "openai_endpoint_kind", "openai_base_url", "openai_api_version",
          "openai_auth_header", "openai_api_key"}
_LOCAL = {"ollama_url", "ollama_embed_url", "ollama_allowlist"}

_TRACKED = _CLOUD | _LOCAL | set(_BUILD_KEYS) | {"embed_dim", "embed_provider", "model_catalog", "ai_registry"}


def _uses(data):
    for key, name in (("live", "公開中"), ("standby", "待機中")):
        slot = data.get(key)
        if not slot:
            continue
        cfg = slot["settings"]
        if not cfg.get("model"):
            continue
        label = "構築中" if data.get("target") == key else name
        provider = cfg.get("provider")
        addr = cfg["url"] if provider in ("ollama", "infinity") else "cloud"
        yield addr, cfg["model"], f"{label}の検索データ{slot['slot']}", provider


def published_uses():
    result = []
    for row in store.list_worlds_db():
        data = state.read(row["world_id"])
        if data:
            result.extend((addr, name, "embed", label) for addr, name, label, _ in _uses(data))
    return result


def _registered(registry, addr, name):
    return any(m.get("name") == name and m.get("embed") for m in
               (registry or {}).get(addr, {}).get("models", []))


def _models(settings, addr):
    provider = "openai" if addr == "cloud" else "ollama"
    entry = model_catalog.catalog_entry(provider, "embed", settings)
    return set(entry["allowed"]) | {entry["default"]}


def _allowed(addr, settings):
    try:
        llm_hosts.assert_ollama_url_allowed(addr, system_settings=settings)
    except llm_hosts.SsrfBlocked:
        return False
    return True


def _cloud_lost(before, after, updates):
    return (keys.openai_key_target(before) != keys.openai_key_target(after)
            or before.get("openai_api_version") != after.get("openai_api_version")
            or before.get("cloud_provider") != after.get("cloud_provider")
            or ("openai_api_key" in updates and before.get("openai_api_key")
                and not after.get("openai_api_key")))


def validate(data, before, updates):
    after = {**before, **updates}
    for addr, name, label, provider in _uses(data):
        if addr == "cloud" and _CLOUD.intersection(updates) and _cloud_lost(before, after, updates):
            raise HTTPException(409, f"{label}の接続先を変更・解除できません。")
        if addr != "cloud" and _LOCAL.intersection(updates) and _allowed(addr, before) and not _allowed(addr, after):
            raise HTTPException(409, f"{label}の接続先を許可先に残してください。")
        if "ai_registry" in updates and not _registered(after.get("ai_registry"), addr, name):
            raise HTTPException(409, f"{label}の埋め込みモデルは解除できません。")
        if provider != "infinity" and "model_catalog" in updates and name in _models(before, addr) - _models(after, addr):
            raise HTTPException(409, f"{label}のモデルを使用可能な一覧に残してください。")


@contextmanager
def protect(updates):
    """公開先の初期登録と保存を、検索データの操作と直列化する。"""
    with ExitStack() as stack:
        if _TRACKED.intersection(updates):
            for row in store.list_worlds_db():
                world = row["world_id"]
                if not row.get("last_sig") and not state.read(world):
                    continue
                _, data = stack.enter_context(state.locked(world))
                validate(data, store._read_system_settings_fresh(), updates)
        yield
