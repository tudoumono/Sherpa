"""`ollama_url`（個人の Ollama 接続先）設定の API テスト。

RV是正:
  - item 1: 管理者の中央既定（`system_settings.ollama_url`）が個人未設定の利用者へ実際に効くこと。
    以前は `user_settings.ollama_url` の既定値がハードコード（`http://localhost:11434`）だったため、
    行が無い利用者でも常に個人値が優先扱いとなり、中央既定へ絶対に到達しなかった。
  - 既存値は保持し、個人による新規指定やクリアを拒否する。

要 Postgres。DB 不可は SKIP（他の tests/api/test_*settings*.py と同じ流儀）。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from _test_users import register_test_uid
from sherpa import auth, keys, store
from sherpa.api import app


def _sfx() -> str:
    return str(time.time_ns())[-13:]


def _try_init() -> bool:
    try:
        store.init_schema()
        return True
    except Exception as e:
        pytest.skip(f"DB down: {e}")


def _mk_user(uid: str, password: str, role: str = "user") -> None:
    store.upsert_user(uid, email=f"{uid}@ollamaurl.local", display_name=uid,
                      password_hash=auth.hash_password(password), role=role, status="active")
    register_test_uid(uid)


def _login(uid: str, password: str) -> TestClient:
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/auth/login", json={"username": uid, "password": password})
    assert r.status_code == 200, r.text
    return c


def _admin_client():
    sfx = _sfx()
    uid, pw = f"ourladm{sfx}", f"OurlAdm{sfx}"
    _mk_user(uid, pw, role="admin")
    return _login(uid, pw)


def _clear_system_settings() -> None:
    try:
        with store._connect() as c:
            c.execute("DELETE FROM system_settings")
        store._invalidate_system_settings_cache()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clean_system_settings():
    _clear_system_settings()
    yield
    _clear_system_settings()


def test_fresh_user_ollama_url_is_unset_and_resolves_to_central_default():
    """行が無い（一度も設定を保存していない）利用者は `ollama_url`（生値）が空文字で返り、
    実行時解決（`keys.resolve_ollama_url`）は組み込み既定（localhost）に従う。"""
    if not _try_init():
        pytest.skip("DB down")
    sfx = _sfx()
    uid, pw = f"ourlfresh{sfx}", f"pw-{sfx}"
    _mk_user(uid, pw)
    c = _login(uid, pw)
    r = c.get("/settings")
    assert r.status_code == 200, r.text
    assert r.json()["ollama_url"] == ""
    assert keys.resolve_ollama_url(store.get_settings(uid)) == keys.DEFAULT_OLLAMA_URL


def test_fresh_user_follows_admin_central_default_not_hardcoded_localhost():
    """重大バグ是正: 管理者が中央既定を localhost 以外（allowlist 登録済みホスト）へ変更すると、
    個人未設定の利用者はその中央既定へ実際に切り替わる（以前は個人側のハードコード既定が常に
    優先され、中央既定へ絶対に到達しなかった）。"""
    if not _try_init():
        pytest.skip("DB down")
    admin = _admin_client()
    r = admin.put("/admin/settings", json={
        "ollama_allowlist": ["10.7.7.7:11434"], "ollama_url": "http://10.7.7.7:11434"})
    assert r.status_code == 200, r.text

    sfx = _sfx()
    uid, pw = f"ourlcentral{sfx}", f"pw-{sfx}"
    _mk_user(uid, pw)
    c = _login(uid, pw)
    r2 = c.get("/settings")
    assert r2.status_code == 200, r2.text
    assert r2.json()["ollama_url"] == ""   # 個人は未設定のまま
    assert keys.resolve_ollama_url(store.get_settings(uid)) == "http://10.7.7.7:11434"


def test_saving_unrelated_field_does_not_pin_ollama_url_to_a_stale_value():
    """重大バグ是正: `ollama_url` に触れない PUT（他フィールドだけの保存）を挟んでも、個人の
    `ollama_url` は未設定のまま焼き付かない。以前は行が無い利用者の既定値がハードコードだった
    ため、無関係な保存のたびにその瞬間の（ハードコードの）値が個人設定として確定してしまい、
    後から管理者が中央既定を変えても追従できなくなっていた。"""
    if not _try_init():
        pytest.skip("DB down")
    admin = _admin_client()
    assert admin.put("/admin/settings", json={
        "ollama_allowlist": ["10.7.7.8:11434"], "ollama_url": "http://10.7.7.8:11434"}).status_code == 200

    sfx = _sfx()
    uid, pw = f"ourlpin{sfx}", f"pw-{sfx}"
    _mk_user(uid, pw)
    c = _login(uid, pw)
    assert c.put("/settings", json={"system_prompt": "自分の好み"}).status_code == 200
    assert c.get("/settings").json()["ollama_url"] == ""

    # 管理者が中央既定を変えても、この利用者はまだ個人未設定＝新しい中央既定へ追従する。
    assert admin.put("/admin/settings", json={
        "ollama_allowlist": ["10.7.7.9:11434"], "ollama_url": "http://10.7.7.9:11434"}).status_code == 200
    assert keys.resolve_ollama_url(store.get_settings(uid)) == "http://10.7.7.9:11434"


@pytest.mark.parametrize("url", ["", None, "http://localhost:11434", "https://ollama.lan:8443",
                                 "http://[2001:db8::1]:11434"])
def test_personal_override_is_rejected_and_existing_setting_is_preserved(url):
    _try_init()
    uid = f"ourllegacy{_sfx()}"
    _mk_user(uid, uid)
    existing = "https://ollama.lan:9443"
    store.update_settings(uid, ollama_url=existing)
    c = _login(uid, uid)
    assert c.put("/settings", json={"ollama_url": url}).status_code == 422
    assert "ollama_url_choice" not in c.get("/settings").json()
    assert store.get_settings(uid)["ollama_url"] == existing


def test_legacy_target_requires_admin_confirmation_and_preserves_local_provider():
    from sherpa import ollama_transition

    _try_init()
    uid, admin = "local" + _sfx(), "admin" + _sfx()
    _mk_user(uid, "test-local")
    _mk_user(admin, "test-admin", role="admin")
    original = "http://localhost:11439"
    store.update_settings(uid, agent="codex", ollama_url=original)
    with pytest.raises(ValueError, match="管理者"):
        ollama_transition.transition(uid, uid)
    with pytest.raises(ValueError, match="管理者"):
        ollama_transition.transition(admin, uid)
    addr = "http://localhost:11435"
    store.set_system_settings(admin, {
        "ollama_url": addr,
        "codex_default_model_provider": "openai",
        "model_catalog": {"ollama": {"codex": {"default": "sample", "allowed": ["sample"]}}},
        "ai_registry": {addr: {"models": [{"name": "sample", "chat": True, "audience": "all"}]}},
    })
    plan = ollama_transition.transition(admin, uid)
    assert plan["destination"] == addr
    assert store.get_settings(uid)["ollama_url"] == original
    store.update_settings(uid, codex_model_provider="ollama")
    with pytest.raises(ValueError, match="再確認"):
        ollama_transition.transition(admin, uid, plan["confirm"])
    assert store.get_settings(uid)["ollama_url"] == original
    plan = ollama_transition.transition(admin, uid)
    assert ollama_transition.transition(admin, uid, plan["confirm"]) == {"migrated": True}
    assert ollama_transition.transition(admin, uid) is None
    current = store.get_settings(uid)
    assert current["ollama_url"] == "" and current["codex_model_provider"] == "ollama"
    assert keys.resolve_ollama_url(current) == addr


def test_admin_releases_old_endpoints_atomically_to_chat_default():
    from fastapi import HTTPException
    from sherpa import chat_methods

    _try_init()
    admin, first, second = [prefix + _sfx() for prefix in ("admin", "first", "second")]
    _mk_user(admin, "test-admin", role="admin")
    for uid in (first, second):
        _mk_user(uid, "test-local")
        store.update_settings(uid, ollama_url="http://localhost:11439", codex_model_provider="ollama")
    client, member = _login(admin, "test-admin"), _login(first, "test-local")
    path = "/admin/users/release-ollama"

    def plans():
        return {u["uid"]: u.get("legacy_ollama") for u in client.get("/admin/users").json()["users"]}

    def payload():
        snapshot = plans()
        return {"confirmations": {uid: snapshot[uid]["confirmation"] for uid in (first, second)}}

    assert "confirmation" not in plans()[first]
    assert member.get("/admin/users").status_code == 403
    addr = "http://sample.internal:11435"
    model = {"name": "demo", "label": "標準", "chat": True, "audience": "all"}
    config = {"ai_registry": {addr: {"models": [model]}},
              chat_methods.DEFAULT_KEY: chat_methods.binding({}, addr, "demo")}
    store.set_system_settings(admin, config)
    assert plans()[first]["previous"] == "http://localhost:11439"
    with pytest.raises(HTTPException, match="移行"):
        chat_methods.resolve(config, store.get_settings(first), "user", chat_methods.default_token(config, {}), False)
    old = payload()
    assert member.post(path, json=old).status_code == 403
    store.update_settings(second, ollama_url="http://localhost:11438")
    assert client.post(path, json=old).status_code == 409
    assert store.get_settings(first)["ollama_url"]
    assert not store.list_audit(actor=admin, action="settings.ollama_released")
    old = payload()
    model["label"] = "変更後"
    store.set_system_settings(admin, config)
    assert client.post(path, json=old).status_code == 409
    latest = payload()
    assert client.post(path, json=latest).json() == {"released": 2}
    assert client.post(path, json=latest).status_code == 409
    assert plans()[first] is None and plans()[second] is None
    for uid in (first, second):
        settings = store.get_settings(uid)
        assert settings["ollama_url"] == settings["codex_model_provider"] == ""
    methods = member.get("/chat/methods").json()
    assert methods[0]["default"] and methods[0]["label"] == "変更後"
    selected, _ = chat_methods.for_worker(first, {"method_id": methods[0]["id"]}, False)
    assert selected["ollama_url"] == addr
    logs = store.list_audit(actor=admin, action="settings.ollama_released")
    assert {r["resource_id"] for r in logs} == {first, second} and "localhost" not in str(logs)


@pytest.mark.parametrize("provider", ["openai", "azure"])
def test_release_to_cloud_does_not_override_external_review(provider):
    from fastapi import HTTPException
    from sherpa import chat_methods

    _try_init()
    admin, uid = "admin" + _sfx(), "local" + _sfx()
    _mk_user(admin, "test-admin", role="admin")
    _mk_user(uid, "test-local")
    client = _login(admin, "test-admin")
    store.update_settings(uid, ollama_url="http://localhost:11439/?hidden=sample", codex_model_provider="ollama")
    config = {"openai_endpoint_kind": provider, "external_send_review": {"state": "pending", "routes": ["unselected"]},
              "ai_registry": {"cloud": {"models": [{"name": "demo", "label": "標準", "chat": True, "audience": "all"}]}}}
    if provider == "azure":
        config["openai_base_url"] = "https://res.openai.azure.com/openai/v1"
    config[chat_methods.DEFAULT_KEY] = chat_methods.binding(config, "cloud", "demo")
    store.set_system_settings(admin, config)
    row = next(u for u in client.get("/admin/users").json()["users"] if u["uid"] == uid)
    assert "hidden" not in str(row)
    plan = row["legacy_ollama"]
    assert plan["provider"] == provider
    assert client.post("/admin/users/release-ollama", json={"confirmations": {uid: plan["confirmation"]}}).is_success
    settings, system = store.get_settings(uid), store.get_system_settings()
    assert system["external_send_review"] == config["external_send_review"]
    token = chat_methods.default_token(system, settings)
    assert token
    with pytest.raises(HTTPException, match="外部送信"):
        chat_methods.resolve(system, settings, "user", token, False, uid)
    approved = {**system, "external_send_review": {"state": "approved", "routes": ["unselected"]}}
    selected, _ = chat_methods.resolve(approved, settings, "user", token, False, uid)
    assert selected["method_id"] == token and selected["ollama_url"] is None
