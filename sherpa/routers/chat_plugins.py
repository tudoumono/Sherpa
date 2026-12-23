"""配置されたチャット拡張を読み直し、回答ワーカーの定義と照合する。"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from sherpa import answer_diagnostic, chat_extensions, extension_outputs, plugin_directory, store
from sherpa.store.settings import SettingsChangedError
from sherpa.deps import _current_user, _require_admin

router = APIRouter(prefix="/admin/chat-plugins")


def _details(item: chat_extensions.Definition) -> dict:
    outputs = []
    for spec in item.specs.values():
        automatic = extension_outputs.instructions(spec)
        entry = {**spec, "instructions": automatic,
                 "full_prompt": chat_extensions.task_prompt(item.prompt, automatic)}
        if "schema" in spec:
            entry["schema_text"] = json.dumps(spec["schema"], ensure_ascii=False, indent=2)
        outputs.append(entry)
    return {
        "name": item.manifest.name, "action": item.manifest.action, "revision": item.revision,
        "prompt": item.prompt, "outputs": outputs,
        "full_prompt": None if outputs else chat_extensions.task_prompt(item.prompt),
    }


@router.post("/reload")
def reload_chat_plugins(request: Request, response: Response):
    admin = _require_admin(_current_user(request))
    response.headers["Cache-Control"] = "private, no-store"
    errors = {}
    active = plugin_directory.enabled(plugin_directory.switches())
    try:
        current = chat_extensions.catalog(errors=errors, active=active, discover=True)
    except (OSError, ValueError):
        raise HTTPException(503, "プラグインの配置先と読み取り権限を確認してください。") from None
    status, worker, problems = answer_diagnostic.plugin_revisions()
    try:
        recorded = plugin_directory.revisions() or {}
    except ValueError:
        recorded = None
    items = []
    for key in dict.fromkeys([*current, *errors, *worker, *problems]):
        if key in current:
            details = _details(current[key])
        else:
            details = {"name": key, "action": "", "revision": None, "prompt": "", "outputs": [],
                       "full_prompt": None}
            errors.setdefault(key, "Web 側に定義がありません。配置先を確認してください。")
        worker_error = None
        if key in problems:
            filename = "定義" if problems[key] == "definition" else problems[key]
            worker_error = f"回答ワーカーで {filename} を読み込めません。配置先、読み取り権限、内容を確認してください。"
        baseline = recorded.get(key) if recorded is not None else None
        invalid = recorded is None or (key in recorded and not plugin_directory.valid_revision(baseline))
        items.append(dict(details, id=key, enabled=key in active, worker_revision=worker.get(key), error=errors.get(key),
                          worker_error=worker_error, revision_error=invalid,
                          enabled_revision=None if invalid else baseline))
    store.audit(admin["uid"], "admin.chat_plugins.reload", "chat_plugins",
                detail={"web_count": len(current), "errors": len(errors.keys() | problems.keys()), "worker_status": status,
                        "matches": sum(bool(i["revision"]) and i["revision"] == i["worker_revision"] for i in items)})
    return {"directory": str(plugin_directory.directory()), "items": items, "worker_status": status, "checked_at": datetime.now(timezone.utc).isoformat()}


class PluginToggle(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: chat_extensions.Identifier
    enabled: bool
    revision: chat_extensions.Revision | None = None


@router.post("/toggle")
def toggle_chat_plugin(request: Request, change: PluginToggle):
    admin = _require_admin(_current_user(request))
    key = change.id
    if not plugin_directory.valid_id(key):
        raise HTTPException(422, "この ID は使用できません。")
    previous = plugin_directory.switches()
    active = plugin_directory.enabled(previous)
    if change.enabled:
        if key in active:
            raise HTTPException(409, "すでに有効です。再読み込みしてください。")
        status, worker, _ = answer_diagnostic.plugin_revisions()
        if status != "ok":
            raise HTTPException(503, "回答ワーカーの定義を確認できません。再読み込みしてください。")
        item = chat_extensions.catalog(active=[*active, key]).get(key)
        if not item or item.revision != change.revision or worker.get(key) != item.revision:
            raise HTTPException(409, "定義が変更されたか、回答ワーカーと一致しません。再読み込みしてください。")
    elif key not in active:
        raise HTTPException(409, "すでに無効です。再読み込みしてください。")
    field = plugin_directory.SETTING
    updates = {field: {**(previous or {}), key: change.enabled}}
    expected = {field: previous}
    if change.enabled:
        try:
            recorded = plugin_directory.revisions()
        except ValueError:
            raise HTTPException(409, "有効化時の比較記録が不正です。設定を確認してください。") from None
        updates[plugin_directory.REVISIONS] = {**(recorded or {}), key: item.revision}
        expected[plugin_directory.REVISIONS] = recorded
    try:
        store.set_system_settings(admin["uid"], updates, expected=expected)
    except SettingsChangedError:
        raise HTTPException(409, "利用設定が変更されました。再読み込みしてください。") from None
    return {"enabled": change.enabled}
