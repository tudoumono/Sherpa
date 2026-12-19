"""個人の Ollama 接続先を管理者の登録したローカル接続先へ移す。"""
from __future__ import annotations

import hashlib
import json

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


def transition(actor, uid, confirmation=None):
    """運用者の確認時と同じ利用者・送信先・モデルの場合だけ切り替える。"""
    from . import store
    from .store.settings import _ENV_SEED_LOCK

    with store._connect() as c:
        c.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
        if not c.execute("SELECT uid FROM users WHERE uid=%s AND role='admin' AND status='active' FOR SHARE",
                         (actor,)).fetchone():
            raise ValueError("有効な管理者を指定してください。")
        row = c.execute("SELECT user_id, ollama_url, agent, codex_model_provider, updated_at "
                        "FROM user_settings WHERE user_id=%s FOR UPDATE", (uid,)).fetchone()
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
