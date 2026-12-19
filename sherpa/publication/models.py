"""検索時と再取り込み時に構築時の埋め込み先を復元する。認証情報は保存しない。"""
from __future__ import annotations

from sherpa import embed_config, keys, llm, store
from . import binding

_BUILD_KEYS = ("arms_enabled", "legacy_backend", "ocr_enabled", "rag_llm_render")


def _target(system, url):
    return binding.fingerprint(url or [keys.openai_key_target(system), system.get("openai_api_version")])


def settings(world):
    system = store._read_system_settings_fresh()
    with binding.select(world, None):
        ec = embed_config.cfg(system_settings=system, probe=False) or {}
    provider = ec.get("provider")
    url = ec.get("url")
    if provider == "openai":
        provider = llm.openai_endpoint_kind(system)
    return {"provider": provider, "model": ec.get("model"), "dimensions": ec.get("dim"),
            "target": _target(system, url), "url": url,
            "build": {k: system.get(k) for k in _BUILD_KEYS if k in system}}


def existing(world):
    from sherpa.es import indices

    result = settings(world)
    meta = indices._index_meta(world) or {}
    if meta.get("embed_provider"):
        provider = "openai" if result["provider"] in {"azure", "custom"} else result["provider"]
        if meta["embed_provider"] != provider:
            result["target"] = None
            result["provider"] = meta["embed_provider"]
        result.update(model=meta.get("embed_model"), dimensions=meta.get("dim"))
    return result


def configured(record, system, user, *, probe, index_dim):
    saved = record["settings"]
    provider = saved.get("provider")
    url = saved.get("url")
    if not provider or not saved.get("model") or saved.get("target") != _target(system, url):
        return None
    model = saved["model"]
    dim = saved.get("dimensions") or index_dim
    common = {"model": model, "parallel": embed_config.effective_embed_parallel(system),
              **embed_config._tuning(system)}
    if provider == "ollama":
        if not url:
            return None
        llm.assert_ollama_url_allowed(url, system_settings=system)
        actual = embed_config.ollama_embed_dim(url, model, probe=probe, index_dim=dim,
                                              timeout_s=embed_config.effective_embed_request_timeout(system))
        if actual and dim and actual != dim:
            return None
        return dict(common, provider="ollama", url=url, dim=actual)
    if llm.openai_endpoint_kind(system) != provider or not dim:
        return None
    key = keys.resolve_api_key("openai", user or {}, system_settings=system, strict=True)
    if not key:
        return None
    return dict(common, provider="openai", key=key, dim=dim, system_settings=system)


def build_settings(system):
    record = binding.current()
    if not record:
        return system
    result = dict(system)
    for key in _BUILD_KEYS:
        result.pop(key, None)
    return {**result, **record["settings"].get("build", {})}
