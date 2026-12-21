"""管理者の接続先と登録モデル。使用するモデルだけを実行時の設定に反映する。"""
from __future__ import annotations

import copy
import hashlib
import json
import urllib.error
import urllib.request
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from sherpa import ai_targets, chat_methods, image_input, keys, llm, model_catalog, ops_assistant, store
from sherpa.publication import references
from sherpa.store.settings import SettingsChangedError

from . import base, probes, settings, settings_check

_KEY = "ai_registry"
_TEMPLATES = "chat_method_templates"
_TRACKED = (_KEY, _TEMPLATES, ops_assistant.MODEL_KEY, chat_methods.DEFAULT_KEY, "model_catalog", "ollama_url", "ollama_embed_url", "embed_provider",
            "codex_default_model_provider", "cloud_provider", "openai_endpoint_kind", "openai_base_url",
            "openai_auth_header", "openai_api_version", "vlm", "codex_image_input", "embed_dim")


class Model(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=128)
    chat: StrictBool = False
    embed: StrictBool = False
    image: StrictBool = False
    external: StrictBool = False
    audience: Literal["", "all", "admin"] = ""
    label: str = Field(default="", max_length=40)
    description: str = Field(default="", max_length=240)


class Connection(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=80)
    models: list[Model] = Field(max_length=500)


class MethodTemplate(BaseModel, extra="forbid"):
    label: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=240)


class Registry(BaseModel, extra="forbid"):
    templates: list[MethodTemplate] | None = Field(default=None, max_length=500)
    revision: str
    connections: dict[str, Connection] = Field(max_length=100)
    chat_default: tuple[str, str] | None = None
    approved: StrictBool = False


class Choice(BaseModel, extra="forbid"):
    revision: str
    connection: str
    model: str
    purpose: Literal["chat", "embed", "check", "ops", "ops_reset"]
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
    values = {k: s.get(k) for k in _TRACKED}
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
                item = Model(name=name).model_dump()
                models.append(item)
            item["chat" if use == "codex" else "embed"] = True
            if use == "codex" and name == default:
                item["image"] = image_input.codex_image_input(s, ollama=addr != "cloud")
    return result


def _indices(s):
    from sherpa.routers import embed_tuning
    return embed_tuning.indices(s)


def _uses(s, indices):
    local, embed = _addresses(s)
    refs = []
    choice = s.get(ops_assistant.MODEL_KEY)
    if choice:
        refs.append((choice["connection"], choice["model"], "chat", "運用アシスタント"))
    for addr, provider in (("cloud", "openai"), (local, "ollama")):
        name = model_catalog.codex_model(provider, s)
        inherited = provider == "ollama" and model_catalog.codex_model_provider_key(provider, s) != "ollama"
        label = "旧設定で参照するモデル名（Ollama は未指定）" if inherited else "接続先の標準モデル（Codex）"
        refs.append((addr, name, "chat", label))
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
    for index in indices:
        if index.get("model"):
            refs.append(("cloud" if index["provider"] == "openai" else embed, index["model"], "embed", "検索索引"))
    return refs


def ensure_references(s, before, after, indices):
    choice = s.get(ops_assistant.MODEL_KEY)
    if choice and not ops_assistant.selectable(after, choice["connection"], choice["model"]):
        raise HTTPException(409, "運用アシスタントの割り当てを変更してから公開を停止してください。")
    for addr in before.keys() - after.keys():
        if before[addr]["models"]:
            raise HTTPException(409, "先に接続先のモデル登録を解除してください。")
    for addr in ("cloud", *_addresses(s)):
        if addr not in after:
            raise HTTPException(409, "使用中の接続先は削除できません。")
    for addr, name, use, label in _uses(s, indices):
        old = next((m for m in before.get(addr, {}).get("models", []) if m["name"] == name), None)
        new = next((m for m in after.get(addr, {}).get("models", []) if m["name"] == name), None)
        if old and (not new or (old.get(use) and not new.get(use))):
            raise HTTPException(409, f"{label}で使用中のモデルは解除できません。")


def selection(s, addr, name, purpose, *, temporary=False):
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
    settings._refuse_silent_embed_switch(user, updates)
    try:
        with references.protect(updates):
            store.set_system_settings(user["uid"], updates, secret_keys=frozenset({_KEY, chat_methods.DEFAULT_KEY, ops_assistant.MODEL_KEY}),
                                      expected={k: s.get(k) for k in _TRACKED})
    except SettingsChangedError:
        raise HTTPException(409, "設定が変更されました。再読み込みしてください。")
    return {"ok": True}


def _ops_summary(s):
    try:
        return ops_assistant.destination(s)
    except (HTTPException, ValueError, RuntimeError):
        return None


@base.extras_router.get("/admin/ai")
def get_ai(request: Request):
    _admin(request)
    s = store.get_system_settings()
    indices = _indices(s)
    target = ai_targets.embed_target(s)
    from . import method_assignments, settings_view
    kind, url, _, _ = settings_view._effective_openai_endpoint(s)
    connections = registry(s)
    saved = s.get(ops_assistant.MODEL_KEY)
    active = _ops_summary(s)
    inherited = _ops_summary({k: v for k, v in s.items() if k != ops_assistant.MODEL_KEY}) if saved else active
    return {"templates": s.get(_TEMPLATES, []),
            "ops_model": [saved["connection"], saved["model"]] if saved else None, "ops_active": active, "ops_inherited": inherited,
            **method_assignments.summary(s, connections), "revision": _revision(s),
            "cloud_endpoint": {"kind": kind, "base_url": url,
                               "assignable": kind in ("openai", "azure") and bool(keys.openai_key_target(s))},
            "connections": connections, "indices": indices, "uses": _uses(s, indices) + references.published_uses(),
            "local": _addresses(s)[0], "embed": [target.base or "cloud", target.model] if target else None,
            "image": {p: image_input.codex_image_input({"codex_image_input": s.get("codex_image_input")}, ollama=p == "ollama") for p in ("openai", "ollama")}}


def _validate_model(m):
    if m.external and (not m.chat or m.audience != "all"):
        raise HTTPException(422, "外部から選べるのは全員に公開したチャット用の調べ方だけです。")
    pattern = model_catalog.CODEX_MODEL_NAME_RE if m.chat else model_catalog.MODEL_NAME_RE
    if not pattern.fullmatch(m.name) or not (m.chat or m.embed) or (m.image and not m.chat):
        raise HTTPException(422, "モデル名・重複・用途を確認してください。画像はチャットに使用します。")


def _pending_templates(req, system, labels):
    existing = system.get(_TEMPLATES, [])
    if req.templates is None:
        if any(m["label"] in labels for m in existing):
            raise HTTPException(409, "同名の未割り当ての調べ方があります。使用モデル設定でAIを割り当てるか、表示名を変更してください。")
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
    user = _admin(request)
    s = _current(req.revision)
    after = req.model_dump()["connections"]
    before = registry(s)
    if req.templates is not None and not req.chat_default and after == before:
        labels = {m["label"] for conn in before.values() for m in conn["models"] if m.get("audience")}
        return _save(user, s, _pending_templates(req, s, labels))
    default = ai_targets.codex_target({}, s)
    endpoints = set()
    labels = set()
    seen = set()
    for addr, conn in req.connections.items():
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
            _validate_model(m)
            if m.name in names:
                raise HTTPException(422, "この接続先に登録済みのモデルです。")
            names.add(m.name)
            if m.audience:
                m.label = m.label.strip()
                if not m.chat or not m.label or m.label in labels:
                    raise HTTPException(422, "調べ方にはチャットと重複しない表示名を指定してください。")
                labels.add(m.label)
            if (not s.get(chat_methods.DEFAULT_KEY) and not req.chat_default
                    and (chat_methods.endpoint_id(default.base), default.model) == (identity, m.name)
                    and m.audience != "all"):
                old = before.get(addr, {}).get("models", [])
                if m.audience == "admin" or any(x["name"] == m.name and x.get("audience") == "all" for x in old):
                    raise HTTPException(409, "チャットの既定を変更してから公開を停止してください。")
    after = req.model_dump()["connections"]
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
    ensure_references(s, before, after, _indices(s))
    from . import method_assignments
    return _save(user, s, {_KEY: after, **_pending_templates(req, s, labels),
                           **method_assignments.assignment(s, after, req)})


def _check_plan(s, addr, model):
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
    if req.purpose in ("ops", "ops_reset"):
        if not req.approved or req.draft:
            raise HTTPException(422, "運用アシスタントの送信先を確認してください。")
        if req.purpose == "ops_reset":
            if addr or req.model:
                raise HTTPException(422, "解除時は接続先とモデルを空にしてください。")
            return _save(user, s, {ops_assistant.MODEL_KEY: None})
        if not ops_assistant.selectable(connections, addr, req.model):
            raise HTTPException(422, "全員または管理者に公開したチャットモデルを選んでください。")
        update = {ops_assistant.MODEL_KEY: chat_methods.binding(s, addr, req.model)}
        try:
            ops_assistant.destination({**s, **update})
        except (ValueError, RuntimeError):
            raise HTTPException(409, "運用アシスタントの接続設定と許可先を確認してください。") from None
        return _save(user, s, update)
    if addr not in connections or not req.approved:
        raise HTTPException(422, "登録した接続先と実行の承認を確認してください。")
    model = next((m for m in connections[addr]["models"] if m["name"] == req.model), None)
    if req.purpose == "chat":
        raise HTTPException(422, "使用モデル設定で全員に公開した調べ方を選んでください。")
    if req.purpose != "check":
        if req.draft or not model or not model[req.purpose]:
            raise HTTPException(422, "この用途には登録されていません。")
        return _save(user, s, selection(s, addr, req.model, req.purpose))
    from sherpa import ops_background, ops_checks
    if req.draft:
        if req.draft.name != req.model:
            raise HTTPException(422, "確認対象のモデル名が一致しません。")
        candidate = req.draft
    elif model:
        candidate = Model(**model)
    else:
        raise HTTPException(422, "登録モデルを確認してください。")
    ids, pending = _check_plan(s, addr, candidate)
    uid = user["uid"]

    def record(run):
        if candidate.chat:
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
    user = _admin(request)
    s = _current(req.revision)
    if not req.approved or req.connection not in registry(s):
        raise HTTPException(422, "接続先と実行の承認を確認してください。")
    if req.connection != "cloud":
        return probes.admin_ollama_test(probes.OllamaTestReq(ollama_url=req.connection), request)
    store.audit(user["uid"], "openai_endpoint.models", "system_settings", None)
    try:
        key = keys.resolve_api_key("openai", None, system_settings=s, strict=True)
        if not key:
            raise HTTPException(422, "接続先の中央キーを確認してください。")
        query = urllib.request.Request(llm.openai_url("models", s), headers=llm.openai_headers(key, s))
        with llm.urlopen_no_redirect(query, timeout=10) as response:
            data = json.loads(response.read(1_048_576))["data"]
        names = {m["id"] for m in data if model_catalog.MODEL_NAME_RE.fullmatch(m["id"])}
    except urllib.error.HTTPError as exc:
        raise HTTPException(422, f"モデル一覧の取得に失敗しました（HTTP {exc.code}）。接続先・権限を確認してください。")
    except (ValueError, RuntimeError, OSError, KeyError, TypeError):
        raise HTTPException(422, "一覧を取得できません。接続先を確認するかモデル名を手入力してください。")
    return {"ok": True, "models": sorted(names)}
