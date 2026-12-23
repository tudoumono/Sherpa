"""管理者の接続先と登録モデル。使用するモデルだけを実行時の設定に反映する。"""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import urllib.error
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr, StrictBool

from sherpa import ai_targets, chat_methods, image_input, infinity_keys, keys, llm, model_catalog, ops_approval, store
from sherpa.publication import references
from sherpa.store.external_decisions import target_revision
from sherpa.store.settings import SettingsChangedError

from . import base, connection_removal, infinity_connections, probes, settings, settings_check

_KEY = "ai_registry"
_TEMPLATES = "chat_method_templates"
_TRACKED = (_KEY, _TEMPLATES, infinity_connections.ASSIGNMENTS_KEY, model_catalog.OLLAMA_INHERITANCE_DISABLED,
            ops_approval.MODEL_KEY, ops_approval.APPROVAL_KEY, chat_methods.DEFAULT_KEY,
            "arms_enabled", "cloud_connection_removed", chat_methods.ORDER_KEY,
            "model_catalog", "ollama_url", "ollama_embed_url", "embed_provider", "codex_default_model_provider", "cloud_provider", "openai_endpoint_kind", "openai_base_url",
            "openai_auth_header", "openai_api_version", "vlm", "codex_image_input", "embed_dim")


class Model(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=128)
    chat: StrictBool = False
    embed: StrictBool = False
    rerank: StrictBool = False
    image: StrictBool = False
    external: StrictBool = False
    audience: Literal["", "all", "admin"] = ""
    label: str = Field(default="", max_length=40)
    description: str = Field(default="", max_length=240)


class Connection(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["", "infinity"] = ""
    models: list[Model] = Field(max_length=500)


class MethodTemplate(BaseModel, extra="forbid"):
    label: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=240)


class Registry(BaseModel, extra="forbid"):
    method_order: list[str] | None = None
    templates: list[MethodTemplate] | None = Field(default=None, max_length=500)
    revision: str
    connections: dict[str, Connection] = Field(max_length=100)
    infinity_keys: dict[str, SecretStr] | None = Field(default=None, max_length=100)
    chat_default: tuple[str, str] | None = None
    approved: StrictBool = False


class Choice(BaseModel, extra="forbid"):
    revision: str
    connection: str
    model: str
    purpose: Literal["chat", "embed", "check", "ops", "ops_reset", "ops_approve", "ops_revoke",
                     "embed_reset", "rerank", "rerank_reset"]
    approved: StrictBool = False
    draft: Model | None = None


class Discovery(BaseModel, extra="forbid"):
    revision: str
    connection: str
    approved: StrictBool


def _admin(request):
    user = base._current_user(request)
    base._require_admin(user)
    return user


def _revision(s):
    values = {**{k: s.get(k) for k in _TRACKED}, infinity_keys.SETTING: infinity_keys.marks(s)}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _current(revision):
    s = store.get_system_settings()
    if revision != _revision(s):
        raise HTTPException(409, "ほかの管理者が設定を変更しました。再読み込みしてください。")
    return s


def _addresses(s):
    return keys.resolve_ollama_url(None, s), keys.resolve_ollama_url(None, s, purpose="embed")


def registry(s):
    if _KEY in s:
        result = copy.deepcopy(s[_KEY])
        if "cloud" not in result and connection_removal.cloud_configured(s):
            result["cloud"] = {"name": "クラウド", "models": []}
        target = keys.openai_key_target(s)
        for conn in result.values():
            for model in conn["models"]:
                model.setdefault("external", False)
        for model in result.get("cloud", {}).get("models", []):
            bound = model.pop("external_target", None)
            if model.get("external") and (not target or bound != target):
                model["external"] = False
        return result
    local, embed = _addresses(s)
    result = {"cloud": {"name": "クラウド", "models": []}, local: {"name": "Ollama", "models": []}}
    result.setdefault(embed, {"name": "Ollama（埋め込み）", "models": []})
    for addr, provider, use in (("cloud", "codex", "codex"), ("cloud", "openai", "embed"),
                                (local, "ollama", "codex"), (embed, "ollama", "embed")):
        cell = model_catalog.catalog_entry(provider, use, s)
        default = model_catalog.resolve_model(provider, use, None, s)
        models = result[addr]["models"]
        for name in dict.fromkeys([*cell["allowed"], default]):
            if not name:
                continue
            item = next((m for m in models if m["name"] == name), None)
            if item is None:
                item = Model(name=name).model_dump(exclude={"rerank"})
                models.append(item)
            item["chat" if use == "codex" else "embed"] = True
            if use == "codex" and name == default:
                item["image"] = image_input.codex_image_input(s, ollama=addr != "cloud")
    return result


def _indices(s):
    from sherpa.routers import embed_tuning
    return embed_tuning.indices(s)


def _verified_indices(s):
    rows = _indices(s)
    if any(row.get("unavailable") for row in rows):
        raise HTTPException(503, "検索索引の使用状況を確認できないため、解除できません。")
    return rows


def _needs_index_check(before, after):
    retained = {(addr, m["name"]): m for addr, conn in after.items() for m in conn["models"]}
    for addr, conn in before.items():
        for model in conn["models"]:
            current = retained.get((addr, model["name"]))
            if current is None or (model.get("embed") and not current.get("embed")):
                return True
    return False


def _legacy_ollama(s):
    if model_catalog.codex_model_provider_key("ollama", s) == "ollama":
        return None
    name = model_catalog.codex_model("ollama", s)
    return (_addresses(s)[0], name) if name else None


def _stop_inheritance(s, before, after):
    pair = _legacy_ollama(s)
    if pair:
        addr, name = pair

        def registered(connections):
            return any(m["name"] == name and m.get("chat") for m in connections.get(addr, {}).get("models", []))

        if registered(before) and not registered(after):
            return {model_catalog.OLLAMA_INHERITANCE_DISABLED: True}
    return {}


def _uses(s, indices):
    local, embed = _addresses(s)
    refs = []
    choice = ops_approval.saved_pair(s)
    if choice:
        refs.append((choice[0], choice[1], "chat", "運用アシスタント"))
    for addr, provider in (("cloud", "openai"), (local, "ollama")):
        name = model_catalog.codex_model(provider, s)
        if name and (provider != "ollama" or model_catalog.codex_model_provider_key(provider, s) == "ollama"):
            refs.append((addr, name, "chat", "接続先の標準モデル（Codex）"))
        vlm = s.get("vlm") or {}
        if vlm.get("provider") == provider and vlm.get("model"):
            refs.append((addr, vlm["model"], "image", "取り込みの画像認識"))
    target = ai_targets.embed_target(s)
    if target:
        refs.append((target.base or "cloud", target.model, "embed", "埋め込み"))
    for addr, provider in (("cloud", "openai"), (embed, "ollama")):
        if provider == "openai" and s.get("embed_provider") == "ollama":
            continue
        default = model_catalog.resolve_model(provider, "embed", None, s)
        if default and not any(r[:3] == (addr, default, "embed") for r in refs):
            refs.append((addr, default, "embed", "埋め込み（提供元の既定）"))
    return refs + _index_uses(s, indices) + infinity_connections.assignment_uses(s)


def _index_uses(s, indices):
    addresses = {"openai": "cloud", "ollama": _addresses(s)[1]}
    return [(index.get("url") if index["provider"] == "infinity" else addresses.get(index["provider"]),
             index["model"], "embed", "検索索引") for index in indices if index.get("model")]


def embed_uses(s):
    """検索索引と公開・待機・構築中の検索データが使う埋め込みと、確かめられない索引があるか。次回用の指定は含めない。"""
    indices = _indices(s)
    return _index_uses(s, indices) + references.published_uses(), any(row.get("unavailable") for row in indices)


def ensure_references(s, before, after, indices):
    choice = ops_approval.saved_pair(s)
    if choice and not ops_approval.selectable(after, *choice):
        raise HTTPException(409, "運用アシスタントの割り当てを変更してから公開を停止してください。")
    for addr in before.keys() - after.keys():
        if before[addr]["models"]:
            raise HTTPException(409, "先に接続先のモデル登録を解除してください。")
    for addr in ("cloud", *_addresses(s)):
        if addr in before and addr not in after:
            raise HTTPException(409, "使用中の接続先は削除できません。")
    for addr, name, use, label in _uses(s, indices):
        old = next((m for m in before.get(addr, {}).get("models", []) if m["name"] == name), None)
        new = next((m for m in after.get(addr, {}).get("models", []) if m["name"] == name), None)
        if old and (not new or (old.get(use) and not new.get(use))):
            raise HTTPException(409, f"{label}で使用中のモデルは解除できません。")


def selection(s, addr, name, purpose, *, temporary=False):
    infinity_connections.refuse_unsupported(s.get(_KEY), addr)
    if purpose == "chat" and not temporary:
        models = registry(s).get(addr, {}).get("models", [])
        if any(m["name"] == name and m.get("audience") == "admin" for m in models):
            raise HTTPException(422, "管理者のみの調べ方はチャットの既定にできません。")
    local, embed = _addresses(s)
    provider = "openai" if addr == "cloud" else "ollama"
    updates = {}
    if purpose == "chat":
        updates["codex_default_model_provider"] = provider
        if provider == "ollama":
            updates["ollama_url"] = settings_check._validate_central_ollama_url(addr)
            if local != addr and not s.get("ollama_embed_url"):
                updates["ollama_embed_url"] = embed
        else:
            provider = "codex"
        usage = "codex"
    else:
        usage = "embed"
        updates["embed_provider"] = "auto" if provider == "openai" else "ollama"
        if provider == "ollama":
            updates["ollama_embed_url"] = settings_check._validate_central_ollama_url(addr)
    catalog = model_catalog.carry_legacy_extract(s.get("model_catalog") or {})
    cell = model_catalog.catalog_entry(provider, usage, s)
    catalog.setdefault(provider, {})[usage] = {"allowed": list(dict.fromkeys([*cell["allowed"], name])), "default": name}
    updates["model_catalog"] = settings_check._validate_model_catalog(catalog)
    if usage == "embed":
        target = ai_targets.embed_target({**s, **updates})
        if not target or target.provider != provider or target.model != name:
            raise HTTPException(422, "指定の埋め込みモデルを使えません。接続先とキーを確認してください。")
    return updates


def _save(user, s, updates):
    from . import method_assignments
    updates.update(method_assignments.order_update(s, updates))
    settings._refuse_silent_embed_switch(user, updates)
    try:
        with references.protect(updates):
            expected = {k: s.get(k) for k in (*_TRACKED, infinity_keys.SETTING)}
            if updates.get(ops_approval.APPROVAL_KEY) or _KEY in updates:
                expected.update({k: s.get(k) for k in ("openai_api_key", keys.KEY_TARGET_FIELD)})
            store.set_system_settings(user["uid"], updates, secret_keys=frozenset({
                _KEY, infinity_connections.ASSIGNMENTS_KEY, chat_methods.DEFAULT_KEY, ops_approval.MODEL_KEY, ops_approval.APPROVAL_KEY,
                "openai_api_key", keys.KEY_TARGET_FIELD, chat_methods.ORDER_KEY, infinity_keys.SETTING,
            }), expected=expected)
    except SettingsChangedError:
        raise HTTPException(409, "設定が変更されました。再読み込みしてください。")
    return {"ok": True}


def _ops_summary(s):
    saved = ops_approval.saved_pair(s)
    active, status = ops_approval.summary(s)
    inherited = active
    if saved:
        defaults = {k: v for k, v in s.items() if k not in (ops_approval.MODEL_KEY, ops_approval.APPROVAL_KEY)}
        inherited = ops_approval.summary(defaults)[0]
    return {"ops_model": saved, "ops_active": active, "ops_inherited": inherited, "ops_status": status}


@base.extras_router.get("/admin/ai")
def get_ai(request: Request):
    _admin(request)
    s = store.get_system_settings()
    minimal = request.headers.get("prefer") == "return=minimal"
    indices = [] if minimal else _indices(s)
    target = ai_targets.embed_target(s)
    from . import method_assignments, settings_view
    kind, url, _, _ = settings_view._effective_openai_endpoint(s)
    connections = registry(s)
    uses = _uses(s, indices) + references.published_uses()
    revision = _revision(s)
    removals = {addr: connection_removal.plan(s, addr, conn, uses, target, revision)
                for addr, conn in connections.items() if not minimal}
    if any(row.get("unavailable") for row in indices):
        for plan in removals.values():
            plan.setdefault("reason", "検索索引の使用状況を確認できないため、削除できません。")
    return {"templates": s.get(_TEMPLATES, []), "method_order": s.get(chat_methods.ORDER_KEY, []), **_ops_summary(s),
            **method_assignments.summary(s, connections), "revision": revision, "target_revision": target_revision(s),
            "cloud_endpoint": {"kind": kind, "base_url": url,
                               "assignable": kind in ("openai", "azure") and bool(keys.openai_key_target(s))},
            "assignments": infinity_connections.assigned(s), "infinity_key_set": infinity_keys.configured(s),
            "connections": connections, "indices": None if minimal else indices, "uses": uses, "removals": removals,
            "legacy_ollama": _legacy_ollama(s), "local": _addresses(s)[0], "embed": [target.base or "cloud", target.model] if target else None,
            "image": {p: image_input.codex_image_input({"codex_image_input": s.get("codex_image_input")}, ollama=p == "ollama") for p in ("openai", "ollama")}}


@base.extras_router.post("/admin/ai/connections/remove")
def remove_connection(req: Discovery, request: Request):
    user = _admin(request)
    s = store.get_system_settings()
    connections = registry(s)
    addr = req.connection
    if not req.approved or addr not in connections:
        raise HTTPException(422, "削除する接続先と確認内容を確認してください。")
    uses = _uses(s, _verified_indices(s)) + references.published_uses()
    preview = connection_removal.plan(s, addr, connections[addr], uses, ai_targets.embed_target(s), _revision(s))
    return _save(user, s, connection_removal.updates(s, connections, addr, preview, req.revision))


def _validate_model(m, kind=""):
    if kind == infinity_connections.KIND:
        infinity_connections.check_model(m)
        return
    if m.rerank:
        raise HTTPException(422, "再ランキングは Infinity の接続先のモデルだけに指定できます。")
    if m.external and (not m.chat or m.audience != "all"):
        raise HTTPException(422, "外部から選べるのは全員に公開したチャット用の調べ方だけです。")
    pattern = model_catalog.CODEX_MODEL_NAME_RE if m.chat else model_catalog.MODEL_NAME_RE
    if not pattern.fullmatch(m.name) or not (m.chat or m.embed) or (m.image and not m.chat):
        raise HTTPException(422, "モデル名・重複・用途を確認してください。画像はチャットに使用します。")


def _pending_templates(req, system, labels):
    existing = system.get(_TEMPLATES, [])
    if req.templates is None:
        if any(m["label"] in labels for m in existing):
            raise HTTPException(409, "同名の未割り当ての調べ方があります。「調べ方の設定」でAIを割り当てるか、表示名を変更してください。")
        return {}
    if not req.approved:
        raise HTTPException(422, "調べ方の変更を確認してください。")
    pending = []
    used = set(labels)
    for template in req.templates:
        name = template.label.strip()
        if not name or name in used:
            raise HTTPException(422, "調べ方には重複しない表示名を指定してください。")
        used.add(name)
        pending.append({"label": name, "description": template.description.strip()})
    return {_TEMPLATES: pending}


@base.extras_router.put("/admin/ai")
def register(req: Registry, request: Request):
    from . import method_assignments
    user = _admin(request)
    s = _current(req.revision)
    after = infinity_connections.stored_form(req.model_dump()["connections"])
    before = registry(s)
    if req.method_order is not None:
        if req.infinity_keys:
            raise HTTPException(422, "API キーと調べ方の順番は別々に保存してください。")
        return _save(user, s, method_assignments.validate_order(s, before, req))
    if req.templates is not None and not req.chat_default and not req.infinity_keys and after == before:
        labels = {m["label"] for conn in before.values() for m in conn["models"] if m.get("audience")}
        return _save(user, s, _pending_templates(req, s, labels))
    default = ai_targets.codex_target({}, s)
    legacy = _legacy_ollama(s)
    endpoints = set()
    labels = set()
    seen = set()
    for addr, conn in req.connections.items():
        infinity_connections.check_connection(s, before, addr, conn.kind, _addresses(s))
        if addr != "cloud" and settings_check._validate_central_ollama_url(addr) != addr:
            raise HTTPException(422, "Ollama の接続先を確認してください。")
        identity = chat_methods.endpoint_id(addr)
        if identity in endpoints:
            raise HTTPException(422, "同じ接続先を複数登録できません。")
        endpoints.add(identity)
        if not conn.name.strip() or conn.name.strip() in seen:
            raise HTTPException(422, "接続先の名前は空欄・重複にできません。")
        seen.add(conn.name.strip())
        names = set()
        for m in conn.models:
            _validate_model(m, conn.kind)
            if m.name in names:
                raise HTTPException(422, "この接続先に登録済みのモデルです。")
            names.add(m.name)
            if m.audience:
                m.label = m.label.strip()
                if not m.chat or not m.label or m.label in labels:
                    raise HTTPException(422, "調べ方にはチャットと重複しない表示名を指定してください。")
                labels.add(m.label)
            if (not s.get(chat_methods.DEFAULT_KEY) and not req.chat_default
                    and (m.chat or (addr, m.name) != legacy)
                    and (chat_methods.endpoint_id(default.base), default.model) == (identity, m.name)
                    and m.audience != "all"):
                old = before.get(addr, {}).get("models", [])
                if m.audience == "admin" or any(x["name"] == m.name and x.get("audience") == "all" for x in old):
                    raise HTTPException(409, "チャットの既定を変更してから公開を停止してください。")
    after = infinity_connections.stored_form(req.model_dump()["connections"])
    bindings = {m["label"]: (addr, m["name"]) for addr, conn in before.items()
                for m in conn["models"] if m.get("audience") == "all" and m.get("label")}
    for addr, conn in after.items():
        for model in conn["models"]:
            if not model["external"]:
                continue
            prior = bindings.get(model["label"])
            if prior and prior != (addr, model["name"]):
                raise HTTPException(409, "割り当てを変更する調べ方の外部利用を解除してください。")
            if addr == "cloud":
                target = keys.openai_key_target(s)
                if not target or llm.openai_endpoint_kind(s) not in ("openai", "azure"):
                    raise HTTPException(422, "外部利用を許可する送信先を確認してください。")
                model["external_target"] = target
    indices = _verified_indices(s) if _needs_index_check(before, after) else []
    ensure_references(s, before, after, indices)
    return _save(user, s, {_KEY: after, **infinity_keys.updates(s, after, req.infinity_keys), **_stop_inheritance(s, before, after), **_pending_templates(req, s, labels),
                           **method_assignments.assignment(s, after, req)})


def _check_plan(s, addr, model, registered_only=False):
    if infinity_connections.is_infinity(s.get(_KEY), addr):
        return infinity_connections.check_plan(s, addr, model, registered_only)
    _validate_model(model)
    ids = []
    pending = {**s, _KEY: registry(s)}
    if model.chat:
        pending.update(selection(pending, addr, model.name, "chat", temporary=True))
        ids.extend(["codex.codex", "codex.sample_tools"])
        if model.image:
            if not image_input.codex_image_input(pending, ollama=addr != "cloud"):
                raise HTTPException(422, "この接続方式または登録モデルでは画像送信が許可されていません。")
            ids.append("codex.image")
    if model.embed:
        pending.update(selection(pending, addr, model.name, "embed"))
        ids.append("api.embed")
    return ids, pending


@base.extras_router.post("/admin/ai/use", responses={202: {"description": "モデルの動作確認を受け付けました"}})
def use_model(req: Choice, request: Request, background: bool = False):
    user = _admin(request)
    if background and req.purpose != "check":
        raise HTTPException(422, "バックグラウンドで実行できるのは動作確認だけです。")
    s = _current(req.revision)
    addr = req.connection
    connections = registry(s)
    if req.purpose in ("ops", "ops_reset", "ops_approve", "ops_revoke"):
        return _save(user, s, ops_approval.updates(s, user["uid"], req))
    if req.purpose in ("embed_reset", "rerank_reset"):
        return _save(user, s, infinity_connections.release(s, req))
    if addr not in connections or not req.approved:
        raise HTTPException(422, "登録した接続先と実行の承認を確認してください。")
    model = next((m for m in connections[addr]["models"] if m["name"] == req.model), None)
    if req.purpose == "chat":
        raise HTTPException(422, "「調べ方の設定」で全員に公開した調べ方を選んでください。")
    if req.purpose != "check":
        if req.draft or not model or not model.get(req.purpose):
            raise HTTPException(422, "この用途には登録されていません。")
        if infinity_connections.is_infinity(connections, addr):
            return _save(user, s, infinity_connections.assign(s, addr, req.model, req.purpose))
        updates = selection(s, addr, req.model, req.purpose)
        if infinity_connections.assigned(s)[req.purpose]:
            updates.update(infinity_connections.without(s, req.purpose))
        return _save(user, s, updates)
    from sherpa import ops_background, ops_checks
    if req.draft:
        if req.draft.name != req.model:
            raise HTTPException(422, "確認対象のモデル名が一致しません。")
        candidate = req.draft
    elif model:
        candidate = Model(**model)
    else:
        raise HTTPException(422, "登録モデルを確認してください。")
    ids, pending = _check_plan(s, addr, candidate, registered_only=req.draft is None)
    uid = user["uid"]

    def record(run):
        if candidate.chat or candidate.embed or candidate.rerank:
            from . import method_assignments
            method_assignments.record(s, addr, candidate, ids, run, uid)

    try:
        if background:
            run = ops_background.start_checks(ids, True, uid, settings=pending, model=candidate.name,
                                              connection=connections[addr]["name"], on_complete=record)
            return JSONResponse(run, status_code=202)
        run = ops_checks.run_model_checks(ids, pending, True, uid, run_settings=store.get_system_run_settings())
        record(run)
        return run
    except ops_checks.Busy:
        raise HTTPException(409, "別の動作確認が実行中です。")


@base.extras_router.post("/admin/ai/models")
def discover(req: Discovery, request: Request):
    from sherpa import check_steps
    user = _admin(request)
    s = _current(req.revision)
    if not req.approved or req.connection not in registry(s):
        raise HTTPException(422, "接続先と実行の承認を確認してください。")
    if infinity_connections.is_infinity(s.get(_KEY), req.connection):
        return infinity_connections.list_models(user["uid"], s, req.connection)
    if req.connection != "cloud":
        return probes.admin_ollama_test(probes.OllamaTestReq(ollama_url=req.connection), request)
    store.audit(user["uid"], "openai_endpoint.models", "system_settings", None)
    try:
        key = keys.resolve_api_key("openai", None, system_settings=s, strict=True)
        if not key:
            raise HTTPException(422, "接続先の中央キーを確認してください。")
        names = probes.openai_model_names(key, s)
    except urllib.error.HTTPError as exc:
        detail = f"モデル一覧の取得に失敗しました（HTTP {exc.code}）。接続先・権限を確認してください。"
        return JSONResponse({"detail": detail, "stages": check_steps.model_list(exc)}, status_code=422)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, http.client.HTTPException) as exc:
        detail = "一覧を取得できません。接続先を確認するかモデル名を手入力してください。"
        return JSONResponse({"detail": detail, "stages": check_steps.model_list(exc)}, status_code=422)
    return {"ok": True, "models": sorted(names), "stages": check_steps.model_list()}
