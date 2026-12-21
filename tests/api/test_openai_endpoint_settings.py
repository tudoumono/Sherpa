"""GET /settings の接続先表示（`openai_endpoint_kind`・`openai_base_url_host`）と、
admin 専用 POST /admin/settings/openai-endpoint-test の契約。

接続先の判定そのものは `sherpa/llm.py::openai_base_url` / `openai_endpoint_kind` の担当。
要 Postgres。DB 不可は SKIP。
"""
from __future__ import annotations

import io
import shutil
import subprocess
import time
import urllib.error

import pytest
from fastapi.testclient import TestClient

from _test_users import register_test_uid
from sherpa import auth, keys as keys_mod, llm, model_catalog, store
from sherpa.api import app
from sherpa.ingest import graph_extract

_FIXED_LABEL = "(不正な保存値)"
_AZURE_CATALOG = {"codex": {"codex": {"allowed": ["my-deployment"], "default": "my-deployment"}}}


def _sfx() -> str:
    return str(time.time_ns())[-13:]


def _login_new(role: str) -> TestClient:
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    sfx = _sfx()
    uid, pw = f"oaiep{role[0]}{sfx}", f"pw-{sfx}"
    store.upsert_user(uid, email=f"{uid}@openaiendpoint.local", display_name=uid,
                      password_hash=auth.hash_password(pw), role=role, status="active")
    register_test_uid(uid)
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/auth/login", json={"username": uid, "password": pw})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def user_client() -> TestClient:
    return _login_new("user")


@pytest.fixture
def admin_client() -> TestClient:
    return _login_new("admin")


def _patch_endpoint(monkeypatch, kind, base_url):
    monkeypatch.setattr(llm, "openai_endpoint_kind", lambda system_settings=None: kind, raising=False)
    if callable(base_url):
        monkeypatch.setattr(llm, "openai_base_url", base_url, raising=False)
    else:
        monkeypatch.setattr(llm, "openai_base_url", lambda system_settings=None: base_url, raising=False)



def _patch_sys_settings(monkeypatch, value):
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda: value)


def _forbid(msg):
    def _boom(*a, **k):
        raise AssertionError(msg)
    return _boom


# ===== GET /settings の表示 =====

def test_llm_endpoint_helpers_exist_and_are_called_directly():
    """`_openai_endpoint_kind`/`_openai_base_url_host`（system.py）は `llm` の関数を直接呼ぶ
    （欠落を隠す防御を挟まない）。"""
    assert callable(getattr(llm, "openai_endpoint_kind", None))
    assert callable(getattr(llm, "openai_base_url", None))

    from sherpa.routers import system as system_router
    assert system_router._openai_endpoint_kind() in ("openai", "azure", "custom")
    assert isinstance(system_router._openai_base_url_host(), str)


def test_default_env_reports_openai_kind_via_real_get_settings(user_client):
    r = user_client.get("/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["openai_endpoint_kind"] == "openai"
    assert "openai_base_url_host" in body


@pytest.mark.parametrize("kind, base_url, expected_host, absent", [
    # ホスト名のみを返す（パスは含めない）
    ("azure", "https://my-resource.openai.azure.com/openai/v1", "my-resource.openai.azure.com", ["openai/v1"]),
    ("custom", "https://gateway.internal.example.com/v1", "gateway.internal.example.com", []),
    # 表示前の再検証で不合格（クエリ付き・バックスラッシュ混入の旧保存値）なら固定文字列
    ("azure", "https://my-resource.openai.azure.com/openai/v1/?api-version=2024-10-21", _FIXED_LABEL,
     ["api-version"]),
    ("azure", "https://host.example\\internal\\secret", _FIXED_LABEL, ["internal", "secret"]),
])
def test_get_settings_reflects_endpoint_kind_and_host_only(
        monkeypatch, user_client, kind, base_url, expected_host, absent):
    _patch_endpoint(monkeypatch, kind, base_url)
    r = user_client.get("/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["openai_endpoint_kind"] == kind
    assert body["openai_base_url_host"] == expected_host
    for s in absent:
        assert s not in body["openai_base_url_host"]


def test_endpoint_helper_exception_falls_back_safely(monkeypatch, user_client):
    """`llm.openai_base_url()` が例外を投げても GET /settings は 500 にならず空文字へ倒れる。"""
    def _boom(system_settings=None):
        raise RuntimeError("boom")

    _patch_endpoint(monkeypatch, "azure", _boom)
    r = user_client.get("/settings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["openai_endpoint_kind"] == "azure"
    assert body["openai_base_url_host"] == ""


# ===== admin 専用 POST /admin/settings/openai-endpoint-test =====

_EP_TEST = "/admin/settings/openai-endpoint-test"


def test_connection_preview_fetches_only_the_unsaved_azure_model_list(monkeypatch, admin_client):
    before = store.get_system_settings()
    url = "https://preview.example.com/openai/v1"
    calls = []

    def respond(req, timeout):
        calls.append((req.get_method(), req.full_url, req.data, req.get_header("Api-key"), timeout))
        return io.BytesIO(b'{"data":[]}')

    monkeypatch.setattr(llm, "urlopen_no_redirect", respond)
    r = admin_client.post(_EP_TEST, json={
        "provider": "connection", "openai_endpoint_kind": "azure", "openai_base_url": url,
        "openai_api_version": "preview", "openai_auth_header": "api-key", "openai_api_key": "sample-input",
    })
    assert r.status_code == 200
    assert r.json()["ok"] and r.json()["model"] == ""
    assert calls == [("GET", url + "/models?api-version=preview", None, "sample-input", 10)]
    assert store.get_system_settings() == before


@pytest.mark.parametrize("status, hint", [(401, "認証方式"), (403, "権限"), (404, "接続先 URL")])
def test_connection_preview_does_not_expose_upstream_error_or_require_model(monkeypatch, admin_client, status, hint):
    def reject(req, timeout):
        raise urllib.error.HTTPError(req.full_url, status, "DeploymentNotFound", {}, io.BytesIO(b"sample-input"))

    monkeypatch.setattr(llm, "urlopen_no_redirect", reject)
    r = admin_client.post(_EP_TEST, json={
        "provider": "connection", "openai_endpoint_kind": "azure",
        "openai_base_url": "https://preview.example.com/openai/v1", "openai_api_key": "sample-input",
    })
    assert r.status_code == 200 and not r.json()["ok"]
    assert str(status) in r.json()["detail"] and hint in r.json()["detail"]
    assert [s["status"] for s in r.json()["stages"]] == ["ok", "ok", "ng", "skipped"]
    assert all(s not in r.text for s in ("DeploymentNotFound", "sample-input", "preview.example.com", "デプロイ名"))


def test_connection_preview_rejects_malformed_model_list(monkeypatch, admin_client):
    monkeypatch.setattr(llm, "urlopen_no_redirect", lambda req, timeout: io.BytesIO(b'{"data":{}}'))
    r = admin_client.post(_EP_TEST, json={"provider": "connection", "openai_api_key": "sample-input"})
    assert r.status_code == 200 and not r.json()["ok"]


def test_admin_openai_endpoint_test_requires_admin(user_client):
    r = user_client.post(_EP_TEST, json={
        "provider": "openai", "openai_endpoint_kind": "custom",
        "openai_base_url": "https://evil.example.com/v1"})
    assert r.status_code == 403, r.text


def test_admin_openai_endpoint_test_rejects_invalid_base_url_before_probing(monkeypatch, admin_client):
    """http:// や userinfo 付きは 422 で、`complete_json` を呼ばない（通信前の検証）。"""
    monkeypatch.setattr(graph_extract, "complete_json", _forbid("不正な入力なのに complete_json が呼ばれた"))
    for base_url in ("http://evil.example.com/v1", "https://user:pass@evil.example.com/v1"):
        r = admin_client.post(_EP_TEST, json={
            "provider": "openai", "openai_endpoint_kind": "custom", "openai_base_url": base_url})
        assert r.status_code == 422, r.text


def test_admin_openai_endpoint_test_rejects_non_openai_kind_without_base_url(admin_client):
    r = admin_client.post(_EP_TEST, json={"provider": "openai", "openai_endpoint_kind": "azure"})
    assert r.status_code == 422, r.text


def test_admin_openai_endpoint_test_uses_central_key_and_model_not_personal(monkeypatch, admin_client):
    """個人キー許可が有効でも常に中央キー・中央カタログ既定で試す（`user_settings` は常に None）。"""
    captured = {}

    def _fake_complete_json(system, user, cfg, **kw):
        captured["cfg"] = cfg
        return '{"ok":true}'

    monkeypatch.setattr(graph_extract, "complete_json", _fake_complete_json)
    _patch_sys_settings(monkeypatch, {
        "cloud_provider": "openai", "personal_api_keys_allowed": True,
        "openai_api_key": "sk-central-real",
        "model_catalog": {"openai": {"chat": {"allowed": ["gpt-central-deploy"],
                                              "default": "gpt-central-deploy"}}},
    })
    seen_user_settings = []
    real_resolve_api_key = keys_mod.resolve_api_key
    real_resolve_model = model_catalog.resolve_model

    def _spy_resolve_api_key(provider, user_settings, **kw):
        seen_user_settings.append(user_settings)
        return real_resolve_api_key(provider, user_settings, **kw)

    def _spy_resolve_model(provider, usage, user_settings, **kw):
        seen_user_settings.append(user_settings)
        return real_resolve_model(provider, usage, user_settings, **kw)

    monkeypatch.setattr(keys_mod, "resolve_api_key", _spy_resolve_api_key)
    monkeypatch.setattr(model_catalog, "resolve_model", _spy_resolve_model)

    r = admin_client.post(_EP_TEST, json={"provider": "openai"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["model"] == "gpt-central-deploy"
    assert captured["cfg"]["key"] == "sk-central-real"
    assert seen_user_settings, "resolve_api_key/resolve_model が呼ばれなかった"
    assert all(us is None for us in seen_user_settings), \
        f"個人設定（user_settings）が参照されている: {seen_user_settings}"


def test_admin_openai_endpoint_test_input_key_overrides_saved_central_key(monkeypatch, admin_client):
    captured = {}

    def _fake_complete_json(system, user, cfg, **kw):
        captured["cfg"] = cfg
        return '{"ok":true}'

    monkeypatch.setattr(graph_extract, "complete_json", _fake_complete_json)
    _patch_sys_settings(monkeypatch, {"cloud_provider": "openai", "openai_api_key": "sk-old-saved-key"})

    r = admin_client.post(_EP_TEST, json={"provider": "openai", "openai_api_key": "sk-input-in-progress"})
    assert r.status_code == 200, r.text
    assert captured["cfg"]["key"] == "sk-input-in-progress"


_SAVED_CUSTOM = {"cloud_provider": "openai", "openai_api_key": "sk-saved-central-key",
                 "openai_endpoint_kind": "custom", "openai_base_url": "https://saved.example.com/v1"}
_OTHER_URL = {"openai_endpoint_kind": "custom", "openai_base_url": "https://other.example.com/v1"}


def _spy_probe(monkeypatch):
    calls = []

    def _fake_probe(cfg, timeout=None):
        calls.append(cfg)
        return True, "ok"

    monkeypatch.setattr(graph_extract, "_probe", _fake_probe)
    return calls


@pytest.mark.parametrize("provider", ["openai", "codex", "connection"])
@pytest.mark.parametrize("typed_key", [None, "", "   "])
def test_admin_openai_endpoint_test_changed_target_without_key_does_not_send_saved_key(
        monkeypatch, admin_client, provider, typed_key):
    """接続先を入力中に変えてキーが空なら、保存済みの中央キーを新しい接続先へ送らない。"""
    _patch_sys_settings(monkeypatch, _SAVED_CUSTOM)
    monkeypatch.setattr(llm, "urlopen_no_redirect", _forbid("保存済みのキーを別の接続先に送ろうとした"))
    calls = _spy_probe(monkeypatch)
    body = {"provider": provider, **_OTHER_URL}
    if typed_key is not None:
        body["openai_api_key"] = typed_key

    before_id = _max_audit_id()
    r = admin_client.post(_EP_TEST, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    assert "API キー" in r.json()["detail"]
    assert calls == []
    with store._connect() as c:
        row = c.execute(
            "SELECT outcome, reason FROM audit_log WHERE action = 'openai_endpoint.tested' AND id > %s "
            "ORDER BY id DESC LIMIT 1", (before_id,)).fetchone()
    assert row is not None
    assert (row["outcome"], row["reason"]) == ("deny", "key_required_for_changed_target")


@pytest.mark.parametrize("field, value", [("openai_endpoint_kind", "azure"), ("openai_auth_header", "api-key")])
def test_admin_openai_endpoint_test_changed_kind_or_header_without_key_does_not_send_saved_key(
        monkeypatch, admin_client, field, value):
    _patch_sys_settings(monkeypatch, _SAVED_CUSTOM)
    calls = _spy_probe(monkeypatch)
    body = {"provider": "openai", "openai_base_url": _SAVED_CUSTOM["openai_base_url"], field: value}
    if field == "openai_auth_header":
        body["openai_endpoint_kind"] = "custom"

    r = admin_client.post(_EP_TEST, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    assert calls == []


def test_admin_openai_endpoint_test_same_target_without_key_uses_saved_key(monkeypatch, admin_client):
    _patch_sys_settings(monkeypatch, _SAVED_CUSTOM)
    calls = _spy_probe(monkeypatch)

    r = admin_client.post(_EP_TEST, json={"provider": "openai", "openai_endpoint_kind": "custom",
                                          "openai_base_url": "https://saved.example.com/v1/"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert [c["key"] for c in calls] == ["sk-saved-central-key"]


def test_admin_openai_endpoint_test_back_to_key_target_without_key_uses_saved_key(monkeypatch, admin_client):
    """保存済みのキーが本家向けで今の接続先が別の URL のとき、本家を指定した接続テストは保存済みのキーで試す。"""
    _patch_sys_settings(monkeypatch, {**_SAVED_CUSTOM, keys_mod.KEY_TARGET_FIELD: keys_mod.openai_key_target({})})
    calls = _spy_probe(monkeypatch)

    before_id = _max_audit_id()
    r = admin_client.post(_EP_TEST, json={"provider": "openai", "openai_endpoint_kind": "openai"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert [c["key"] for c in calls] == ["sk-saved-central-key"]
    with store._connect() as c:
        row = c.execute(
            "SELECT outcome, reason FROM audit_log WHERE action = 'openai_endpoint.tested' AND id > %s "
            "ORDER BY id DESC LIMIT 1", (before_id,)).fetchone()
    assert (row["outcome"], row["reason"]) == ("success", None)


@pytest.mark.parametrize("bad", ["/", "  //  "])
def test_admin_openai_endpoint_test_rejects_slash_only_base_url(monkeypatch, admin_client, bad):
    _patch_sys_settings(monkeypatch, _SAVED_CUSTOM)
    calls = _spy_probe(monkeypatch)
    r = admin_client.post(_EP_TEST, json={"provider": "openai", "openai_endpoint_kind": "custom",
                                          "openai_base_url": bad})
    assert r.status_code == 422, r.text
    assert calls == []


def test_admin_openai_endpoint_test_changed_target_with_typed_key_uses_typed_key(monkeypatch, admin_client):
    _patch_sys_settings(monkeypatch, _SAVED_CUSTOM)
    calls = _spy_probe(monkeypatch)

    r = admin_client.post(_EP_TEST, json={"provider": "openai", **_OTHER_URL,
                                          "openai_api_key": "sk-typed-for-other"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert [c["key"] for c in calls] == ["sk-typed-for-other"]


def test_admin_openai_endpoint_test_invalid_saved_target_without_key_does_not_send_saved_key(
        monkeypatch, admin_client):
    """保存済みの接続先が不正で比べられないときは、違うとみなして送らない。"""
    _patch_sys_settings(monkeypatch, {**_SAVED_CUSTOM, "openai_base_url": 12345})
    calls = _spy_probe(monkeypatch)

    r = admin_client.post(_EP_TEST, json={"provider": "openai", **_OTHER_URL})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    assert calls == []


_AZURE_BODY = {"provider": "codex", "openai_endpoint_kind": "azure",
               "openai_base_url": "https://myres.openai.azure.com/openai/v1",
               "openai_api_key": "sk-azure-central-key"}


def test_admin_openai_endpoint_test_codex_branch_shares_pending_snapshot(monkeypatch, admin_client):
    """provider=codex も入力中の接続先 override を同じ pending スナップショットで Azure 判定へ渡し、
    モデルは中央カタログ既定で解決する。"""
    monkeypatch.setattr(graph_extract, "complete_json", lambda system, user, cfg, **kw: '{"ok":true}')
    _patch_sys_settings(monkeypatch, {
        "cloud_provider": "openai", "personal_api_keys_allowed": True,
        "model_catalog": {"codex": {"codex": {"allowed": ["my-azure-deployment"],
                                              "default": "my-azure-deployment"}}}})

    r = admin_client.post(_EP_TEST, json=_AZURE_BODY)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "codex"
    assert body["model"] == "my-azure-deployment"
    assert body["ok"] is True


def test_admin_openai_endpoint_test_codex_ignores_codex_model_field(monkeypatch, admin_client):
    """`codex_model` は無視されカタログ既定（gpt-5.5）で解決され、Azure 判定がブロックして probe に到達しない。"""
    called = []

    def _fake_complete_json(system, user, cfg, **kw):
        called.append(cfg)
        return '{"ok":true}'

    monkeypatch.setattr(graph_extract, "complete_json", _fake_complete_json)
    _patch_sys_settings(monkeypatch, {"cloud_provider": "openai", "personal_api_keys_allowed": True})

    r = admin_client.post(_EP_TEST, json={**_AZURE_BODY, "codex_model": "arbitrary-uncataloged-name"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "codex"
    assert body["model"] == "gpt-5.5"
    assert body["ok"] is False
    assert "デプロイ名" in body["detail"]
    assert called == []


def test_admin_openai_endpoint_test_reports_missing_central_key(monkeypatch, admin_client):
    _patch_sys_settings(monkeypatch, {"cloud_provider": "openai"})   # 共有 DB の状態に依存させない
    r = admin_client.post(_EP_TEST, json={"provider": "openai"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert "管理者が" in body["detail"]


def test_admin_openai_endpoint_test_rejects_invalid_cloud_provider_without_probing(monkeypatch, admin_client):
    """`cloud_provider` が非空の不正値なら、寛容なキー解決で既定 openai 扱いのキーを実送信しない。"""
    _patch_sys_settings(monkeypatch, {"cloud_provider": "not-a-real-provider", "openai_api_key": "sk-central"})
    boom = _forbid("不正な cloud_provider なのに実送信してしまった")
    monkeypatch.setattr(graph_extract, "complete_json", boom)
    monkeypatch.setattr(graph_extract, "_probe", boom)

    r = admin_client.post(_EP_TEST, json={"provider": "openai"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert "cloud_provider" in body["detail"]


def _assert_deny_audit_for_invalid_base_url(row: dict) -> None:
    assert row["outcome"] == "deny"
    assert row["reason"] == "invalid_base_url"
    assert row["severity"] == "warning"
    assert row["detail"]["host"] == _FIXED_LABEL


def _max_audit_id() -> int:
    with store._connect() as c:
        r = c.execute("SELECT COALESCE(MAX(id), 0) AS m FROM audit_log").fetchone()
    return r["m"]


_BAD_INHERITED_BASE_URLS = (
    # kind=azure（接続先の整合検査まで進む）: 文字列だが不正・非文字列・falsy な非文字列
    [("azure", "https://host.example\\internal\\secret")]
    + [("azure", v) for v in (["https://host.example"], {"nested": "value"}, 12345, {}, [], 0, False)]
    # kind=openai／未設定でも型検査が本家既定への早期 return より先に効く
    + [(k, v) for k in ("openai", None) for v in ({}, [], 0, False)]
)


@pytest.mark.parametrize("saved_kind, bad_value", _BAD_INHERITED_BASE_URLS)
def test_admin_openai_endpoint_test_rejects_invalid_inherited_saved_base_url(
        monkeypatch, admin_client, saved_kind, bad_value):
    """`openai_base_url` を省略した接続テストが継承する保存済み値が不正（バックスラッシュ混入・非文字列・
    falsy な非文字列）でも、使用直前の再検証で 422＋deny 監査（固定文字列 host）となり、probe は呼ばれない。
    監査行は直前の最新 id と比べて新規に書かれたことを確認する（古い行で緑にしない）。"""
    saved = {"openai_base_url": bad_value}
    if saved_kind is not None:
        saved["openai_endpoint_kind"] = saved_kind
    _patch_sys_settings(monkeypatch, saved)
    monkeypatch.setattr(graph_extract, "complete_json", _forbid("不正な保存値なのに complete_json が呼ばれた"))

    before_id = _max_audit_id()

    r = admin_client.post(_EP_TEST, json={"provider": "openai"})
    assert r.status_code == 422, f"kind={saved_kind!r} base={bad_value!r}: {r.text}"

    # 一覧（created_at の降順）は他のテストが残した時刻の行に押し出されうるので、連番の id で新しい行だけを引く
    with store._connect() as c:
        new_rows = c.execute(
            "SELECT id, outcome, reason, severity, detail FROM audit_log "
            "WHERE action = 'openai_endpoint.tested' AND id > %s ORDER BY id", (before_id,)).fetchall()
    assert new_rows, "接続テストの監査行が記録されていない（fail-closed で probe 前に記録する契約）"
    row = dict(new_rows[-1])
    assert "internal" not in row["detail"]["host"] and "secret" not in row["detail"]["host"]
    _assert_deny_audit_for_invalid_base_url(row)


@pytest.mark.parametrize("bad_value", [{}, [], 0, False, ["https://host.example"]])
def test_admin_settings_view_does_not_crash_on_falsy_non_string_saved_base_url(
        monkeypatch, admin_client, bad_value):
    """非文字列の保存値でも `GET /admin/settings` は 500 にならず、表示は固定文字列へ倒れる。"""
    _patch_sys_settings(monkeypatch, {"openai_endpoint_kind": "azure", "openai_base_url": bad_value})
    r = admin_client.get("/admin/settings")
    assert r.status_code == 200, f"{bad_value!r}: {r.text}"
    body = r.json()
    assert body["openai_endpoint"]["effective"]["base_url"] == _FIXED_LABEL
    assert body["openai_endpoint"]["configured"]["base_url"] == bad_value
