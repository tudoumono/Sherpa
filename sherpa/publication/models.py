"""検索時と再取り込み時に構築時の埋め込み先を復元する。認証情報は保存しない。"""
from __future__ import annotations

from sherpa import embed_config, embed_infinity, keys, llm, store
from . import binding

_BUILD_KEYS = ("arms_enabled", "legacy_backend", "ocr_enabled", "rag_llm_render")


def _target(system, url):
    return binding.fingerprint(url or [keys.openai_key_target(system), system.get("openai_api_version")])


def settings(world):
    """次回の作成に使う設定。Infinity の割り当てがあればそれを使う（次元は作成の直前に測るので、ここでは不明）。"""
    system = store._read_system_settings_fresh()
    chosen = embed_infinity.assignment(system)
    if not chosen:
        return _current(world, system)
    url = chosen["connection"]
    return {"provider": embed_infinity.PROVIDER, "model": chosen["model"], "dimensions": None,
            "target": _target(system, url), "url": url, "build": _build(system)}


def display_endpoint(saved):
    """管理画面には接続先のホストとポートだけを返す。"""
    from sherpa.connectivity_base import endpoint_of

    if not saved.get("model"):
        return None
    if saved.get("url"):
        url = saved["url"]
        return endpoint_of(url) if saved.get("target") == _target({}, url) else None
    if saved.get("provider") not in {"openai", "custom", "azure"}:
        return None
    try:
        system = store.get_system_settings()
        if saved.get("target") and saved["target"] == _target(system, None):
            return endpoint_of(llm.openai_base_url(system))
    except (ValueError, RuntimeError):
        return None
    return None


def changed(before, now):
    """作成の前後で設定が変わったか。`now` の次元が不明なら、作成時に測った次元とは比べない。"""
    if now.get("provider") == embed_infinity.PROVIDER and now.get("dimensions") is None:
        now = {**now, "dimensions": before.get("dimensions")}
    return before != now


def _build(system):
    return {k: system.get(k) for k in _BUILD_KEYS if k in system}


def _current(world, system):
    """現行の検索の設定。Infinity の割り当ては影響しない。"""
    with binding.select(world, None):
        ec = embed_config.cfg(system_settings=system, probe=False) or {}
    provider = ec.get("provider")
    url = ec.get("url")
    if provider == "openai":
        provider = llm.openai_endpoint_kind(system)
    return {"provider": provider, "model": ec.get("model"), "dimensions": ec.get("dim"),
            "target": _target(system, url), "url": url, "build": _build(system)}


def existing(world, *, preview=False):
    from sherpa.es import indices

    system = store._read_system_settings_fresh()
    result = _current(world, system)
    if preview:
        if not (store.get_world(world) or {}).get("last_sig"):
            return result
        meta, failed = indices._index_meta_read(world, timeout=2)
        if failed:
            return None
    else:
        meta = indices._index_meta(world)
    meta = meta or {}
    if meta.get("embed_provider"):
        provider = "openai" if result["provider"] in {"azure", "custom"} else result["provider"]
        if meta["embed_provider"] != provider:
            result["target"] = None
            result["provider"] = meta["embed_provider"]
            if provider_url := meta.get("embed_url"):
                result.update(url=provider_url, target=_target(system, provider_url))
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
    if provider in ("ollama", embed_infinity.PROVIDER):
        if not url:
            return None
        try:  # 使えない接続先は例外にせず、検索が語句だけで続けられるようにする
            if provider == "ollama":
                llm.assert_ollama_url_allowed(url, system_settings=system)
            else:
                embed_infinity.require_allowed(system, url, model)
        except llm.PreflightRejected:
            return None
    if provider == embed_infinity.PROVIDER:
        if not dim and probe:
            dim = embed_infinity.dimension(url, model, timeout_s=embed_config.effective_embed_request_timeout(system))
        return dict(common, provider=provider, url=url, dim=dim)
    if provider == "ollama":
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
