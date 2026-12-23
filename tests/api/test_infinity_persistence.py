"""AI の接続先と用途の割り当ての永続化（実 DB）。旧設定の引き継ぎ・読み直し・再起動・保存の失敗を通常の API で確かめる。
設計: docs/proposals/2026-12-23-AI接続先とモデルの割り当て.md「1. 接続先と通信」「2. 設定の引き継ぎと用途の選択」

要 Postgres。全体設定は各テストの前後で全消去する。Infinity・Ollama へは接続しない。検索索引（ES）の読み取りだけを差し替える。
"""
from __future__ import annotations

import copy
import json

import pytest

from _fresh_import import run_script
from sherpa import ai_targets, chat_methods, store
from sherpa.routers.extras import ai_registry
from test_system_settings import _boom, _clear_system_settings, _insert_raw_setting, _new_client

_AI = "/admin/ai"
CHAT, EMBED = "http://localhost:11437", "http://localhost:11438"
A, B = "http://gpu.internal:7997", "http://gpu.internal:7998"
SHARED = "demo/shared"
_KEPT = ("connections", "assignments", "embed", "local", "chat_default", "templates", "method_order")


def _old_model(name, **values):
    """Infinity に対応する前の版が保存したモデルの形（`rerank` の欄が無い）。"""
    return {"name": name, "chat": False, "embed": False, "image": False, "external": False,
            "audience": "", "label": "", "description": "", **values}


# 接続先の台帳ができる前の版の設定
_BEFORE_REGISTRY = {
    "ollama_url": CHAT, "ollama_embed_url": EMBED, "embed_provider": "ollama",
    "codex_default_model_provider": "ollama",
    "ollama_allowlist": ["gpu.internal:7997", "gpu.internal:7998"],
    "model_catalog": {"ollama": {
        "codex": {"allowed": ["demo-chat"], "default": "demo-chat"},
        "embed": {"allowed": ["demo-embed", "demo-embed-next"], "default": "demo-embed"}}},
}
_OLD_ROWS = {
    "cloud": {"name": "クラウド", "models": []},
    CHAT: {"name": "回答用", "models": [_old_model("demo-chat", chat=True, audience="all", label="標準")]},
    EMBED: {"name": "埋め込み用", "models": [_old_model("demo-embed", embed=True),
                                         _old_model("demo-embed-next", embed=True)]},
}
# 接続先の台帳はあるが、Infinity（`kind`）に対応する前の版の設定
_WITH_REGISTRY = {**_BEFORE_REGISTRY, "ai_registry": _OLD_ROWS,
                  chat_methods.DEFAULT_KEY: chat_methods.binding({}, CHAT, "demo-chat")}

old_settings = pytest.mark.parametrize("old", [_BEFORE_REGISTRY, _WITH_REGISTRY],
                                       ids=["before-registry", "with-registry"])


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(ai_registry, "_indices", lambda s: [])
    _clear_system_settings()
    yield
    _clear_system_settings()


@pytest.fixture
def admin():
    return _new_client("admin", "infadm")[0]


def _save_old(old):
    for key, value in old.items():
        _insert_raw_setting(key, value)
    return _reload()


def _reload():
    """設定キャッシュを捨てて DB から読み直す。"""
    store._invalidate_system_settings_cache()
    return store.get_system_settings()


def _view(admin):
    response = admin.get(_AI)
    assert response.status_code == 200, response.text
    return response.json()


def _kept(view):
    return {key: view[key] for key in _KEPT}


def _ok(response):
    assert response.status_code == 200, response.text


def _put(admin, connections):
    return admin.put(_AI, json={"revision": _view(admin)["revision"], "connections": connections})


def _use(admin, purpose, connection="", model="", revision=None):
    return admin.post(_AI + "/use", json={"revision": revision or _view(admin)["revision"], "purpose": purpose,
                                          "connection": connection, "model": model, "approved": True})


def _remove(admin, addr):
    plan = _view(admin)["removals"][addr]
    return admin.post(_AI + "/connections/remove",
                      json={"revision": plan.get("revision", ""), "connection": addr, "approved": True})


def _register_both(admin):
    """同じホストの別ポートに、同名のモデルを違う用途で登録する。"""
    _ok(_put(admin, {
        **_view(admin)["connections"],
        A: {"name": "検索用A", "kind": "infinity",
            "models": [{"name": SHARED, "embed": True}, {"name": "demo/embed-only", "embed": True}]},
        B: {"name": "検索用B", "kind": "infinity", "models": [{"name": SHARED, "embed": True, "rerank": True}]},
    }))


def _without_infinity(stored):
    return {k: v for k, v in stored.items() if k not in ("ai_registry", "ai_assignments")}


# ===== 旧設定の引き継ぎ =====

@old_settings
def test_old_settings_are_shown_and_kept_without_rewriting(admin, old):
    stored = _save_old(old)
    assert stored == old
    view = _view(admin)
    assert view["embed"] == [EMBED, "demo-embed"] and view["local"] == CHAT
    assert view["chat_default"] == [CHAT, "demo-chat"]
    assert view["assignments"] == {"embed": None, "rerank": None}
    if "ai_registry" in old:
        assert view["connections"] == _OLD_ROWS
    else:
        names = {addr: [m["name"] for m in conn["models"]] for addr, conn in view["connections"].items()}
        assert names[CHAT] == ["demo-chat"] and names[EMBED] == ["demo-embed", "demo-embed-next"]
    assert _reload() == old, "表示だけで保存済みの設定が変わっている"
    assert _view(admin) == view


@old_settings
def test_old_connections_keep_working_after_infinity_is_added(admin, old):
    before = _save_old(old)
    view = _view(admin)
    _register_both(admin)
    _ok(_use(admin, "embed", A, SHARED))

    stored = _reload()
    assert _without_infinity(stored) == _without_infinity(before)
    rows = {addr: conn for addr, conn in stored["ai_registry"].items() if addr not in (A, B)}
    assert rows == view["connections"], "既存の接続先の保存の形が変わっている"
    after = _view(admin)
    assert (after["embed"], after["local"], after["chat_default"]) == (
        view["embed"], view["local"], view["chat_default"])
    assert ai_targets.codex_target({}, stored) == ai_targets.codex_target({}, before)

    # 現行の埋め込みの切り替えと、使用中のモデルの保護は今までどおり働く
    _ok(_use(admin, "embed", EMBED, "demo-embed-next"))
    _reload()
    switched = _view(admin)
    assert switched["embed"] == [EMBED, "demo-embed-next"]
    assert switched["assignments"] == {"embed": None, "rerank": None}
    rows = copy.deepcopy(switched["connections"])
    rows[EMBED]["models"] = [m for m in rows[EMBED]["models"] if m["name"] != "demo-embed-next"]
    assert _put(admin, rows).status_code == 409


def test_old_chat_default_is_resolved_to_the_same_destination(admin):
    before = _save_old(_WITH_REGISTRY)
    token = chat_methods.default_token(before, {})
    _register_both(admin)
    _ok(_use(admin, "rerank", B, SHARED))
    stored = _reload()
    assert token and chat_methods.default_token(stored, {}) == token
    selected, system = chat_methods.resolve(stored, {}, "user", token, False)
    assert selected["ollama_url"] == CHAT
    assert ai_targets.codex_target(selected, system).model == "demo-chat"


# ===== 複数の Infinity =====

def test_assignments_and_defaults_survive_reload(admin):
    before = _save_old(_WITH_REGISTRY)
    _register_both(admin)
    _ok(_use(admin, "embed", A, SHARED))
    _ok(_use(admin, "rerank", B, SHARED))
    view = _view(admin)
    stored = _reload()
    assert _view(admin) == view
    assert stored["ai_assignments"] == {"embed": {"connection": A, "model": SHARED},
                                        "rerank": {"connection": B, "model": SHARED}}
    assert _without_infinity(stored) == _without_infinity(before)
    uses = {(m["name"], m["embed"], m["rerank"]) for m in view["connections"][A]["models"]}
    assert uses == {(SHARED, True, False), ("demo/embed-only", True, False)}
    model, = view["connections"][B]["models"]
    assert (model["name"], model["embed"], model["rerank"]) == (SHARED, True, True)

    # 表示名の変更と片方の用途の変更は、もう片方の割り当てに影響しない
    view["connections"][A]["name"] = "表示名を変更"
    _ok(_put(admin, view["connections"]))
    _ok(_use(admin, "embed", A, "demo/embed-only"))
    _reload()
    changed = _view(admin)
    assert changed["connections"][A]["name"] == "表示名を変更"
    assert changed["assignments"] == {"embed": [A, "demo/embed-only"], "rerank": [B, SHARED]}
    assert (changed["embed"], changed["chat_default"]) == ([EMBED, "demo-embed"], [CHAT, "demo-chat"])


def test_assigned_connection_is_protected_after_reload_until_released(admin):
    _save_old(_WITH_REGISTRY)
    _register_both(admin)
    _ok(_use(admin, "embed", A, SHARED))
    _ok(_use(admin, "rerank", B, SHARED))
    stored = _reload()

    for addr in (A, B, CHAT, EMBED):
        assert _remove(admin, addr).status_code == 409, addr
    rows = _view(admin)["connections"]
    for change in ({"models": []}, {"models": [{**rows[B]["models"][0], "rerank": False}]}):
        assert _put(admin, {**rows, B: {**rows[B], **change}}).status_code == 409
    assert _reload() == stored

    _ok(_use(admin, "rerank_reset"))
    _reload()
    _ok(_remove(admin, B))
    _reload()
    view = _view(admin)
    assert B not in view["connections"]
    assert view["connections"] == {addr: conn for addr, conn in rows.items() if addr != B}
    assert view["assignments"] == {"embed": [A, SHARED], "rerank": None}
    assert _remove(admin, A).status_code == 409


# ===== 保存の失敗と競合 =====

def test_failed_save_keeps_everything_and_can_be_retried(admin, monkeypatch):
    """監査を残せない保存は取り消し、復旧後は同じ操作をそのままやり直せる。"""
    _save_old(_WITH_REGISTRY)
    _register_both(admin)
    _ok(_use(admin, "embed", B, SHARED))
    stored, view = _reload(), _view(admin)
    renamed = copy.deepcopy(view["connections"])
    renamed[A]["name"] = "保存できない変更"
    retry = {"revision": view["revision"], "connections": renamed}

    with monkeypatch.context() as broken:
        broken.setattr(store, "_audit_insert", _boom)
        assert admin.put(_AI, json=retry).status_code == 500
        assert _use(admin, "rerank", B, SHARED, view["revision"]).status_code == 500
        assert _use(admin, "embed_reset", revision=view["revision"]).status_code == 500
        assert _remove(admin, A).status_code == 500
        assert _view(admin) == view
        assert _reload() == stored

    _ok(admin.put(_AI, json=retry))
    _reload()
    saved = _view(admin)
    assert saved["connections"] == renamed and saved["assignments"] == view["assignments"]


def test_change_saved_by_another_process_is_not_overwritten(admin):
    """このプロセスのキャッシュが古いままでも、別のプロセスが保存した割り当てを消さない。"""
    _save_old(_WITH_REGISTRY)
    _register_both(admin)
    _reload()
    revision = _view(admin)["revision"]
    other = {"rerank": {"connection": B, "model": SHARED}}
    _insert_raw_setting("ai_assignments", other)

    assert _use(admin, "embed", A, SHARED, revision).status_code == 409
    assert _reload()["ai_assignments"] == other
    _ok(_use(admin, "embed", A, SHARED))
    _reload()
    assert _view(admin)["assignments"] == {"embed": [A, SHARED], "rerank": [B, SHARED]}


# ===== 再起動 =====

# 起動時の env の取り込みは、同じ処理を呼ぶ healthz で流す（常駐のスレッドは起こさない）
_RESTART = """
import json
from fastapi.testclient import TestClient
from sherpa.api import app
client = TestClient(app)
assert client.get("/healthz").status_code == 200
response = client.get("/admin/ai", headers={"prefer": "return=minimal"})
assert response.status_code == 200, response.text
print(json.dumps(response.json()))
"""


def _restarted_view():
    """新しいプロセスで起動時の処理を流した後の表示。env の接続先は、保存済みの接続先を上書きしないことも兼ねて渡す。"""
    out = run_script(_RESTART, timeout=90, env={
        "SHERPA_AUTH_DISABLED": "1", "SHERPA_AUTH_MODE": None, "SHERPA_ENV": None,
        "SHERPA_DISABLE_EMBED": None, "OLLAMA_URL": "http://env.internal:11434"})
    return json.loads(out.splitlines()[-1])


@pytest.mark.slow
@old_settings
def test_settings_survive_restart_before_and_after_infinity_is_added(admin, old):
    _save_old(old)
    view = _view(admin)
    assert _kept(_restarted_view()) == _kept(view)
    stored = _reload()
    assert {key: stored.get(key) for key in old} == old

    _register_both(admin)
    _ok(_use(admin, "embed", A, SHARED))
    _ok(_use(admin, "rerank", B, SHARED))
    view, stored = _view(admin), _reload()
    restarted = _restarted_view()
    assert _kept(restarted) == _kept(view)
    assert restarted["assignments"] == {"embed": [A, SHARED], "rerank": [B, SHARED]}
    assert _reload() == stored
