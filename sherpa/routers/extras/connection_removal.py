"""接続先を削除する前の利用先の確認と、同時に解除する設定。"""
from __future__ import annotations

import hmac
import json
import secrets

from fastapi import HTTPException

from sherpa import chat_methods, infinity_keys, keys, ops_approval

from . import infinity_connections

_SECRET = secrets.token_bytes(32)
_CLOUD_FIELDS = ("openai_endpoint_kind", "openai_base_url", "openai_auth_header", "openai_api_version", "openai_api_key")


def cloud_configured(settings):
    return any(settings.get(key) for key in _CLOUD_FIELDS)


def _reason(settings, addr, conn, uses, embed):
    default = settings.get(chat_methods.DEFAULT_KEY) or {}
    if default.get("connection") == addr:
        return "「調べ方の設定」でチャットの既定を別の接続先に変更してください。"
    ops = ops_approval.saved_pair(settings)
    if ops and ops[0] == addr:
        return "「運用アシスタント」の画面で専用指定を変更または解除してください。"
    from sherpa.ingest import arms
    if "vision" in (settings.get("arms_enabled") or arms.env_default_arm_names()):
        provider = str((settings.get("vlm") or {}).get("provider") or "ollama").strip().lower()
        if addr == ("cloud" if provider == "openai" else keys.resolve_ollama_url(None, settings)):
            return "「取り込み設定」で画像認識の接続先を変更するか、視覚読み取りを無効にしてください。"
    if any(row[0] == addr for row in infinity_connections.assignment_uses(settings)):
        return "この接続先は埋め込みまたは再ランキングに割り当てられています。先に「検索設定」で割り当てを解除してください。"
    for target, _, purpose, label in uses:
        if target != addr:
            continue
        if purpose == "embed" and label not in ("埋め込み", "埋め込み（提供元の既定）"):
            return f"{label}で使用中です。先に検索データの利用先を変更してください。"
    if embed and (embed.base or "cloud") == addr:
        return "「検索設定」で埋め込みに別の接続先を選んでください。"
    if settings.get("embed_provider") == "ollama" and addr == keys.resolve_ollama_url(None, settings, purpose="embed"):
        return "「検索設定」で埋め込みに別の接続先を選んでください。"
    if any(m.get("audience") for m in conn["models"]):
        return "「調べ方の設定」でこの接続先の調べ方を他のAIに変更するか、割り当てを解除してください。"
    return ""


def plan(settings, addr, conn, uses, embed, revision):
    reason = _reason(settings, addr, conn, uses, embed)
    if reason:
        return {"reason": reason}
    messages = [f"登録モデル {len(conn['models'])}件も解除します。モデル本体と会話履歴は残ります。"]
    if addr == "cloud":
        messages.append("接続先の設定と中央 API キーを削除します。クラウドを指定した処理は利用できなくなります。")
        if not settings.get("codex_default_model_provider"):
            messages.append("AI を自動選択する処理は、認証状態によって Ollama に切り替わる場合があります。")
    elif addr in infinity_keys.configured(settings):
        messages.append("この接続先の API キーも削除します。")
    elif addr == keys.resolve_ollama_url(None, settings):
        messages.append(f"Ollama の既定の接続先は {keys.DEFAULT_OLLAMA_URL} になります。個人設定は変更しません。")
    # キーの再登録も検出し、キーやその単純なハッシュを画面に返さない。
    payload = json.dumps([revision, addr, settings.get("openai_api_key"), messages], ensure_ascii=False)
    token = hmac.digest(_SECRET, payload.encode(), "sha256").hex()
    return {"revision": token, "message": "\n".join(messages)}


def updates(settings, connections, addr, preview, revision):
    if preview.get("reason"):
        raise HTTPException(409, preview["reason"])
    if not revision or revision != preview.get("revision"):
        raise HTTPException(409, "接続先の設定が変更されました。再読み込みしてください。")
    # ほかの接続先の外部利用許可と送信先の印をそのまま残す。
    stored = settings.get("ai_registry", connections)
    change = {"ai_registry": {key: value for key, value in stored.items() if key != addr}}
    change.update(infinity_keys.updates(settings, change["ai_registry"]))
    if addr == "cloud":
        change.update(dict.fromkeys(_CLOUD_FIELDS))
        change["cloud_connection_removed"] = True
    else:
        for key in ("ollama_url", "ollama_embed_url"):
            if settings.get(key) == addr:
                change[key] = None
    return change
