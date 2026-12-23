"""運用アシスタント専用のモデル指定・外部送信の承認と、実行時の接続先の照合。"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import HTTPException

from sherpa import agent_constructs, chat_methods, keys, llm, model_catalog, store

MODEL_KEY = "ops_model"
APPROVAL_KEY = "ops_external_approval"
_CHOOSE = "「運用アシスタント」の画面で接続先を確認し、専用モデルを選び直してください。"
_APPROVE = "運用アシスタントの外部送信が未承認です。「運用アシスタント」の画面で「再承認して指定」または「外部送信を許可して専用に指定」を押し、外部送信を許可してください。"


def selectable(connections, addr, model):
    return any(m.get("name") == model and m.get("chat") is True and m.get("audience") in ("all", "admin")
               and m.get("label") for m in connections.get(addr, {}).get("models", []))


def matches_endpoint(bound, settings):
    if not isinstance(bound, dict):
        return False
    try:
        return bound == chat_methods.binding(settings, "cloud", bound.get("model"))
    except (HTTPException, ValueError, RuntimeError):
        return False


def saved_pair(settings):
    if MODEL_KEY not in settings:
        return None
    choice = settings[MODEL_KEY]
    if isinstance(choice, dict):
        addr, model = choice.get("connection"), choice.get("model")
        if isinstance(addr, str) and isinstance(model, str) and model_catalog.CODEX_MODEL_NAME_RE.fullmatch(model):
            if addr == "cloud" or addr in settings.get("ai_registry", {}):
                return [addr, model]
    return ["", ""]  # 保存値が壊れている場合も、既定モデルへ切り替えない。


def _selection(settings):
    pair = saved_pair(settings)
    if pair is None:
        provider = agent_constructs.codex_model_provider({}, system_settings=settings)
        addr = "cloud" if provider == "openai" else keys.resolve_ollama_url({}, settings)
        return addr, model_catalog.codex_model(provider, settings)
    if not pair[0]:
        raise HTTPException(409, _CHOOSE)
    return pair


def _require_approval(settings, status):
    grant = settings.get(APPROVAL_KEY)
    choice = settings.get(MODEL_KEY)
    if not choice or not isinstance(grant, dict) or grant.get("binding") != choice:
        raise HTTPException(409, _APPROVE)
    actor, timestamp = grant.get("approved_by"), grant.get("approved_at")
    if not isinstance(actor, str) or not actor.strip() or not isinstance(timestamp, str):
        raise HTTPException(409, _APPROVE)
    try:
        if datetime.fromisoformat(timestamp).tzinfo is None:
            raise ValueError
    except ValueError:
        raise HTTPException(409, _APPROVE) from None
    status.update(approved=True, approved_by=actor, approved_at=timestamp)
    try:
        llm.assert_openai_io_allowed()
    except (ValueError, RuntimeError):
        raise HTTPException(409, "システム全体で外部通信が停止しています。接続設定を確認してください。") from None
    if not keys.resolve_api_key("openai", {}, settings, strict=True):
        raise HTTPException(409, "運用調査にはこの接続先の組織のキーが必要です。")


def _resolve(settings, status):
    addr, model = _selection(settings)
    external = addr == "cloud"
    kind = llm.openai_endpoint_kind(settings) if external else "ollama"
    status.update(external=external, kind=kind, model=model)
    if not model:
        raise HTTPException(409, _CHOOSE)
    if external:
        if kind not in {"openai", "azure"}:
            raise HTTPException(409, "運用調査の接続先を確認してください。")
        url = llm.openai_base_url(settings)
        llm.assert_openai_base_url_allowed(url)
        llm.assert_openai_endpoint_consistent(kind, settings.get("openai_base_url"))
    else:
        url = addr
        llm.assert_ollama_url_allowed(url, system_settings=settings)
    parsed = urlsplit(url)
    if parsed.username is not None or parsed.password is not None or not parsed.hostname or parsed.query or parsed.fragment:
        raise HTTPException(409, _CHOOSE)
    status["host"] = parsed.netloc
    if MODEL_KEY in settings:
        if (not selectable(settings.get("ai_registry", {}), addr, model)
                or settings[MODEL_KEY] != chat_methods.binding(settings, addr, model)):
            raise HTTPException(409, _CHOOSE)
    if external:
        _require_approval(settings, status)
    identity = settings[MODEL_KEY] if external else [kind, url, model]
    token = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return {"kind": kind, "model": model, "host": parsed.netloc, "target": token}, url


def resolve(settings, status=None):
    try:
        return _resolve(settings, status if status is not None else {})
    except (ValueError, RuntimeError, TypeError, AttributeError, KeyError):
        raise HTTPException(409, _CHOOSE) from None


def summary(settings):
    state = dict(kind="", host="", model="", external=False, approved=False, available=False,
                 reason="", approved_by=None, approved_at=None)
    try:
        active, _ = resolve(settings, state)
    except HTTPException as exc:
        state["reason"] = exc.detail
        active = None
    else:
        state["available"] = True
    return active, state


def updates(settings, actor, req):
    """指定・承認・撤回を同じ設定の更新として保存する。"""
    if not req.approved or req.draft:
        raise HTTPException(422, "変更内容を確認してください。")
    if req.purpose in ("ops_reset", "ops_revoke"):
        if req.connection or req.model:
            raise HTTPException(422, "解除時は接続先とモデルを空にしてください。")
        if req.purpose == "ops_revoke":
            return {APPROVAL_KEY: None}
        return {MODEL_KEY: None, APPROVAL_KEY: None}
    addr, model = req.connection, req.model
    if (addr == "cloud") != (req.purpose == "ops_approve"):
        raise HTTPException(422, "運用アシスタント専用の外部送信許可と接続先を確認してください。")
    if not selectable(settings.get("ai_registry", {}), addr, model):
        raise HTTPException(422, "全員または管理者に公開したチャットモデルを選んでください。")
    choice = chat_methods.binding(settings, addr, model)
    grant = None
    if addr == "cloud":
        grant = {"binding": choice, "approved_by": actor, "approved_at": datetime.now(UTC).isoformat()}
    change = {MODEL_KEY: choice, APPROVAL_KEY: grant}
    resolve({**settings, **change})
    return change


def recheck(settings, target, key):
    """毎回の起動直前に、確認時と同じ許可、接続先、組織のキーで実行できることを照合する。"""
    latest = store._read_system_settings_fresh(connect_timeout=3, statement_timeout_ms=3000)
    selected, _ = resolve(latest)
    if (selected["target"] != target or latest.get(MODEL_KEY) != settings.get(MODEL_KEY)
            or latest.get(APPROVAL_KEY) != settings.get(APPROVAL_KEY)
            or (selected["kind"] != "ollama" and keys.resolve_api_key("openai", {}, latest, strict=True) != key)):
        raise HTTPException(409, "運用アシスタントの送信設定が変わりました。画面を開き直してください。")
