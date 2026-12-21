"""個人の Ollama 接続先を管理者の登録したローカル接続先へ移す。"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets

from . import llm_hosts

MESSAGE = "ローカルAIの接続先を確定できないため送信を停止しました。管理者に移行の確認を依頼してください。"


def permits(user, system, selected=None):
    """移行前の質問は保存されたローカル接続先だけに送れる。"""
    from . import send_target

    saved = (user or {}).get("ollama_url")
    if not saved or user.get("method_id"):
        return True
    if selected is not None:
        if saved.rstrip("/") != selected.rstrip("/"):
            return False
    elif send_target.current(user, system) != send_target.OLLAMA:
        return False
    if llm_hosts.endpoint_locality(saved) != "on_prem":
        return False
    try:
        llm_hosts.assert_ollama_url_allowed(saved, system_settings=system or {})
    except llm_hosts.SsrfBlocked:
        return False
    return True


def _destination(system):
    from . import model_catalog

    addr = system.get("ollama_url")
    if not addr or llm_hosts.endpoint_locality(addr) != "on_prem":
        raise ValueError(MESSAGE)
    try:
        llm_hosts.assert_ollama_url_allowed(addr, system_settings=system)
    except llm_hosts.SsrfBlocked:
        raise ValueError(MESSAGE) from None
    model = model_catalog.codex_model("ollama", system)
    models = (system.get("ai_registry") or {}).get(addr, {}).get("models", [])
    if not any(m.get("chat") is True and m.get("name") == model and m.get("audience") == "all" for m in models):
        raise ValueError(MESSAGE)
    return addr, model


_SECRET = secrets.token_bytes(32)
_FIELDS = "user_id, ollama_url, agent, codex_model_provider, updated_at"
_CHANGED = "個人設定または調べ方が変更されました。ユーザー一覧を読み込み直してください。"


def _lock_admin(c, actor):
    from sherpa.store.settings import _ENV_SEED_LOCK

    c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
    if not c.execute("SELECT uid FROM users WHERE uid=%s AND role='admin' AND status='active' FOR SHARE",
                     (actor,)).fetchone():
        raise ValueError("有効な管理者を指定してください。")


def _locked_user(c, uid):
    return c.execute(f"SELECT {_FIELDS} FROM user_settings WHERE user_id=%s FOR UPDATE", (uid,)).fetchone()


def _admin_default(c):
    from fastapi import HTTPException
    from . import chat_methods, llm
    from .routers.extras import ai_registry

    fields = [chat_methods.DEFAULT_KEY, "ai_registry", "openai_endpoint_kind", "openai_base_url",
              "openai_auth_header", "openai_api_version", "cloud_provider", "ollama_allowlist",
              "ollama_url", "ollama_embed_url", "model_catalog"]
    system = {r["key"]: r["value"] for r in c.execute(
        "SELECT key, value FROM system_settings WHERE key = ANY(%s)", (fields,))}
    if not isinstance(system.get(chat_methods.DEFAULT_KEY), dict):
        return None
    try:
        token = chat_methods.default_token(system, {})
        item = next(item for addr, item in chat_methods._published(system, "user") if item["id"] == token)
        addr = system[chat_methods.DEFAULT_KEY]["connection"]
        if addr == "cloud":
            addr = llm.openai_base_url(system)
        else:
            updates = ai_registry.selection(system, addr, item["model"], "chat", temporary=True)
            llm_hosts.assert_ollama_url_allowed(addr, system_settings={**system, **updates})
    except (HTTPException, ValueError, llm_hosts.SsrfBlocked, StopIteration, KeyError, TypeError):
        return None
    return {"method": item["label"], "model": item["model"], "provider": item["provider"],
            "destination": addr, "id": token}


def _confirmation(actor, row, default):
    payload = json.dumps([actor, row, default], sort_keys=True, default=str).encode()
    return hmac.digest(_SECRET, payload, "sha256").hex()


def admin_previews(actor):
    """旧接続先を持つ利用者だけを一覧に補足する。"""
    from . import store

    with store._connect() as c:
        rows = c.execute(f"SELECT {_FIELDS} FROM user_settings WHERE ollama_url <> ''").fetchall()
        if not rows:
            return {}
        default = _admin_default(c)
    previews = {}
    for row in rows:
        url = row["ollama_url"]
        hp = llm_hosts._canonical_host_port(url)
        old = "形式が不正なため非表示"
        if hp:
            host, port = hp
            host = f"[{host}]" if ":" in host else host
            old = f"{url.partition(':')[0]}://{host}:{port}"
        preview = {"previous": old}
        if default:
            preview.update(default, confirmation=_confirmation(actor, row, default))
            del preview["id"]
        previews[row["user_id"]] = preview
    return previews


def use_admin_default(actor, confirmations):
    """確認した全員の接続先と提供元の指定を同じトランザクションで解除する。"""
    from . import store

    with store._connect() as c:
        _lock_admin(c, actor)
        default = _admin_default(c)
        if not default:
            raise ValueError(_CHANGED)
        for uid in sorted(confirmations):
            row = _locked_user(c, uid)
            if not row or not row["ollama_url"] or not hmac.compare_digest(
                    _confirmation(actor, row, default).encode(), confirmations[uid].encode()):
                raise ValueError(_CHANGED)
            c.execute("UPDATE user_settings SET ollama_url='', codex_model_provider='', updated_at=now() "
                      "WHERE user_id=%s", (uid,))
            store._audit_insert(c, actor, "settings.ollama_released", "user", uid,
                                detail={"provider": default["provider"], "method_id": default["id"]})


def transition(actor, uid, confirmation=None):
    """運用者の確認時と同じ利用者・送信先・モデルの場合だけ切り替える。"""
    from . import store

    with store._connect() as c:
        _lock_admin(c, actor)
        row = _locked_user(c, uid)
        if not row or not row["ollama_url"]:
            return None
        system = {r["key"]: r["value"] for r in c.execute(
            "SELECT key, value FROM system_settings WHERE key IN ('ai_registry','model_catalog','ollama_url')")}
        addr, model = _destination(system)
        signature = json.dumps([actor, row, addr, model], sort_keys=True, default=str).encode()
        token = hashlib.sha256(signature).hexdigest()
        if confirmation is None:
            return {"destination": addr, "model": model, "confirm": token}
        if confirmation != token:
            raise ValueError("設定が変更されました。移行先を再確認してください。")
        c.execute("UPDATE user_settings SET ollama_url='', codex_model_provider='ollama', updated_at=now() "
                  "WHERE user_id=%s", (uid,))
        store._audit_insert(c, actor, "settings.ollama_migrated", "user", uid,
                            detail={"provider": "ollama", "model": model})
        return {"migrated": True}


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    try:
        result = transition(args.admin, args.user, args.confirm)
    except ValueError as e:
        parser.error(str(e))
    print(json.dumps(result, ensure_ascii=False) if result else "移行対象はありません。")


if __name__ == "__main__":
    main()
