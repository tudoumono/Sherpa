"""中央の API キーと、キーを向けた接続先の印（実 DB）のテスト。

- 接続先を変える保存は新しいキーが要る（無ければ 422・監査は拒否）。接続テスト・保存・通常の実行が同じ判定を使う。
- 環境変数のキーは、向け先の接続先が曖昧なく決まるときだけ、キーと印を同じ書き込みで取り込む。

要 Postgres。前準備は test_system_settings と同じもの（全体設定を各テストの前後で全消去する）。
"""
from __future__ import annotations

import logging

import pytest

from sherpa import store
from test_system_settings import _clear_system_settings, _insert_raw_setting, _new_client, _put


@pytest.fixture(autouse=True)
def _clean_system_settings():
    try:
        store.init_schema()
    except Exception as e:
        pytest.skip(f"DB down: {e}")
    _clear_system_settings()
    yield
    _clear_system_settings()


@pytest.fixture
def admin_pair():
    return _new_client("admin", "sysadm")


@pytest.fixture
def admin(admin_pair):
    return admin_pair[0]


@pytest.fixture
def admin_uid(admin_pair) -> str:
    return admin_pair[1]


# ===== 接続先を変えるときの中央キー（保存済みのキーを別の接続先へ送らない） =====

_OLD_KEY = "sk-old-central-key-0001"
_NEW_KEY = "sk-new-central-key-0002"
_OTHER = {"openai_endpoint_kind": "custom", "openai_base_url": "https://other.example.com/v1"}


def _last_settings_audit(admin_uid):
    rows = store.list_audit(action="system_settings.updated", actor=admin_uid, limit=1)
    assert rows, "system_settings.updated が監査に残っていない"
    return rows[0]


def test_put_changed_target_without_key_is_rejected_and_audited(admin, admin_uid):
    from sherpa import keys
    assert _put(admin, {"openai_api_key": _OLD_KEY}).status_code == 200

    r = _put(admin, dict(_OTHER))
    assert r.status_code == 422, r.text
    assert "API キー" in r.json()["detail"]

    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert sysset.get("openai_endpoint_kind") is None and sysset.get("openai_base_url") is None
    assert keys.resolve_api_key("openai", None, system_settings=sysset) == _OLD_KEY
    row = _last_settings_audit(admin_uid)
    assert (row["outcome"], row["reason"]) == ("deny", "key_required_for_changed_target")
    dumped = repr(dict(row))
    assert _OLD_KEY not in dumped and "other.example.com/v1" not in dumped


@pytest.mark.parametrize("change", [
    {"openai_endpoint_kind": "azure", "openai_base_url": "https://res.openai.azure.com/openai/v1"},
    {"openai_auth_header": "api-key"},
])
def test_put_changed_kind_or_header_without_key_is_rejected(admin, change):
    assert _put(admin, {**_OTHER, "openai_api_key": _OLD_KEY}).status_code == 200
    assert _put(admin, change).status_code == 422


def test_put_changed_target_with_new_key_uses_new_key_there(admin):
    from sherpa import keys, llm
    assert _put(admin, {"openai_api_key": _OLD_KEY}).status_code == 200
    r = _put(admin, {**_OTHER, "openai_api_key": _NEW_KEY})
    assert r.status_code == 200, r.text
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert keys.resolve_api_key("openai", None, system_settings=sysset) == _NEW_KEY
    assert llm.openai_url("models", system_settings=sysset) == "https://other.example.com/v1/models"


def test_queued_turn_rejects_new_key_for_changed_target(admin, admin_uid):
    from sherpa import chat_run, keys, scope_sel
    assert _put(admin, {"openai_api_key": _OLD_KEY}).status_code == 200
    queued = chat_run.turn_request("質問", "v1", admin_uid, scope_sel.ALL, False,
                                   settings={}, sys_settings=store.get_system_settings())
    assert _put(admin, {**_OTHER, "openai_api_key": _NEW_KEY}).status_code == 200
    with pytest.raises(keys.InvalidCloudProviderConfigError, match="接続先"):
        chat_run.run_fn_factory_from_request(queued)(1)


def test_put_other_fields_or_clearing_key_with_target_change_is_allowed(admin):
    from sherpa import keys
    assert _put(admin, {"openai_api_key": _OLD_KEY}).status_code == 200
    assert _put(admin, {"web_search_allowed": True}).status_code == 200
    assert _put(admin, {"openai_api_version": "2024-10-21"}).status_code == 200
    r = _put(admin, {**_OTHER, "openai_api_key": ""})
    assert r.status_code == 200, r.text
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert sysset.get("openai_base_url") == _OTHER["openai_base_url"]
    assert keys.resolve_api_key("openai", None, system_settings=sysset) is None


def test_saved_key_is_not_resolved_after_target_changed_outside_save(admin):
    """印が今の接続先と食い違う状態（DB を直接書き換えた）では、通常の実行のキー解決がキーを返さない。"""
    from sherpa import keys
    assert _put(admin, {"openai_api_key": _OLD_KEY}).status_code == 200
    _insert_raw_setting("openai_endpoint_kind", _OTHER["openai_endpoint_kind"])
    _insert_raw_setting("openai_base_url", _OTHER["openai_base_url"])
    store._invalidate_system_settings_cache()
    assert keys.resolve_api_key("openai", None, system_settings=store.get_system_settings()) is None


@pytest.mark.parametrize("saved, pending, allowed", [
    ({}, {"openai_api_version": "2024-10-21"}, True),
    (_OTHER, {"openai_base_url": "https://other.example.com/v1/"}, True),
    ({}, _OTHER, False),
    (_OTHER, {"openai_base_url": "https://third.example.com/v1"}, False),
    (_OTHER, {"openai_endpoint_kind": "azure"}, False),
    (_OTHER, {"openai_auth_header": "api-key"}, False),
], ids=["api-version-only", "same-url-trailing-slash", "default-to-custom", "other-url", "other-kind",
        "other-header"])
def test_probe_save_and_resolve_agree_on_key_target(monkeypatch, admin, saved, pending, allowed):
    """接続テスト・保存・通常の実行のキー解決が、同じ接続先の変化に同じ答えを出す（キー入力なし）。"""
    from sherpa import keys
    from sherpa.ingest import graph_extract
    assert _put(admin, {**saved, "openai_api_key": _OLD_KEY}).status_code == 200
    store._invalidate_system_settings_cache()
    saved_state = store.get_system_settings()
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])

    probe = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai", **pending})
    assert probe.status_code == 200, probe.text
    resolved = keys.resolve_api_key("openai", None, system_settings={**saved_state, **pending})
    save = _put(admin, dict(pending))

    assert (probes == [_OLD_KEY]) is allowed
    assert (resolved == _OLD_KEY) is allowed
    assert (save.status_code == 200) is allowed, save.text


def _startup_seed(admin, monkeypatch, env: dict) -> None:
    """env を入れ替えて、起動時の env の取り込み（healthz の再試行の経路）を 1 回流す。"""
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "SHERPA_OPENAI_ENDPOINT_KIND",
                 "SHERPA_OPENAI_AUTH_HEADER", "SHERPA_OPENAI_API_VERSION"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    store._invalidate_system_settings_cache()
    assert admin.get("/healthz").status_code == 200
    store._invalidate_system_settings_cache()


def test_env_seeded_key_is_not_sent_to_endpoint_seeded_in_later_startup(admin, monkeypatch):
    """接続先の取り込みが失敗する起動ではキーも取り込まず、別の起動で入った接続先へ前のキーを送らない。"""
    from sherpa import keys, llm
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, "SHERPA_OPENAI_ENDPOINT_KIND": "azure"})
        assert store.get_system_settings().get("openai_api_key") is None
        assert store.get_system_settings().get("credential_seed_version") is None
        assert store.get_system_settings().get("openai_endpoint_seed_version") is None
        _startup_seed(admin, monkeypatch, {"OPENAI_BASE_URL": _OTHER["openai_base_url"],
                                           "SHERPA_OPENAI_ENDPOINT_KIND": "custom"})
        sysset = store.get_system_settings()
        assert sysset.get("openai_base_url") == _OTHER["openai_base_url"]
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_env_seeded_key_stopped_before_endpoint_seed_is_not_sent_to_later_env_endpoint(admin, monkeypatch):
    """キーを取り込んだ直後に止まり、次の起動で別の接続先が env から入っても、前のキーをその接続先へ送らない。"""
    from sherpa import keys, llm
    from sherpa.startup import env_seed
    try:
        for name in ("OPENAI_BASE_URL", "SHERPA_OPENAI_ENDPOINT_KIND", "SHERPA_OPENAI_AUTH_HEADER",
                     "SHERPA_OPENAI_API_VERSION"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", _OLD_KEY)
        store._invalidate_system_settings_cache()
        env_seed._seed_settings_from_env()
        store._invalidate_system_settings_cache()
        assert store.get_system_settings().get("openai_api_key") == _OLD_KEY
        _startup_seed(admin, monkeypatch, {"OPENAI_BASE_URL": _OTHER["openai_base_url"],
                                           "SHERPA_OPENAI_ENDPOINT_KIND": "custom"})
        sysset = store.get_system_settings()
        assert sysset.get("openai_base_url") == _OTHER["openai_base_url"]
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_env_key_with_invalid_env_endpoint_is_not_seeded_nor_sent_after_env_removed(admin, monkeypatch):
    """env の接続先が不正な起動ではキーも完了の印も入れず、env を外した次の起動でもそのキーを本家へ使わない。"""
    from sherpa import keys, llm
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, "OPENAI_BASE_URL": _OTHER["openai_base_url"],
                                           "SHERPA_OPENAI_ENDPOINT_KIND": "custom",
                                           "SHERPA_OPENAI_AUTH_HEADER": "api_key"})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") is None
        assert sysset.get("credential_seed_version") is None
        llm.set_openai_endpoint_seed_blocked(None)
        _startup_seed(admin, monkeypatch, {})
        sysset = store.get_system_settings()
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_env_key_for_url_overridden_by_saved_openai_kind_is_not_seeded(admin, monkeypatch, caplog):
    """保存済みの種別 openai が env の URL を打ち消すときは、env のキーを取り込まない（警告は項目の名前だけ）。"""
    from sherpa import keys, llm
    from sherpa.startup import env_seed
    monkeypatch.setattr(env_seed, "_last_key_seed_hold", None)
    try:
        assert _put(admin, {"openai_endpoint_kind": "openai"}).status_code == 200
        with caplog.at_level(logging.WARNING, logger="sherpa"):
            _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, "OPENAI_BASE_URL": _OTHER["openai_base_url"]})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") is None
        assert sysset.get("credential_seed_version") is None
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
        held = [r.getMessage() for r in caplog.records if "OPENAI_API_KEY を向ける接続先" in r.getMessage()]
        assert len(held) == 1 and "OPENAI_BASE_URL" in held[0]
        assert _OLD_KEY not in held[0] and "other.example.com" not in held[0]
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_env_seeded_key_and_endpoint_in_same_startup_are_bound(admin, monkeypatch):
    """キーと接続先を同じ起動で取り込むと、そのキーはその接続先に使える。"""
    from sherpa import keys, llm
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, "OPENAI_BASE_URL": _OTHER["openai_base_url"],
                                           "SHERPA_OPENAI_ENDPOINT_KIND": "custom"})
        sysset = store.get_system_settings()
        assert sysset.get(keys.KEY_TARGET_FIELD) == keys.openai_key_target(sysset)
        assert keys.resolve_api_key("openai", None, system_settings=sysset) == _OLD_KEY
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_env_key_target_is_judged_on_settings_reread_under_lock(admin, monkeypatch):
    """取り込みの前に読んだ後で管理者がキーを消して接続先を変えても、env のキーは lock の中で読み直した保存値で判定し、
    向け先が曖昧ならキーも完了の印も入れない。"""
    from sherpa import keys
    from sherpa.startup import env_seed
    saved = {"openai_endpoint_kind": "custom", "openai_base_url": "https://saved.example.com/v1"}
    assert _put(admin, {**saved, "openai_api_key": _OLD_KEY}).status_code == 200
    real_seed = store.seed_system_settings_once

    def _seed_after_admin_save(updates, guard_key, secret_keys=None, **kw):
        if guard_key == env_seed._CREDENTIAL_SEED_MARKER_KEY:
            store.set_system_settings("admin-uid", {**_OTHER, "openai_api_key": None})
        return real_seed(updates, guard_key, secret_keys, **kw)

    for name in ("SHERPA_OPENAI_AUTH_HEADER", "SHERPA_OPENAI_API_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", _NEW_KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", saved["openai_base_url"])
    monkeypatch.setenv("SHERPA_OPENAI_ENDPOINT_KIND", "custom")
    monkeypatch.setattr(store, "seed_system_settings_once", _seed_after_admin_save)
    store._invalidate_system_settings_cache()
    env_seed._seed_settings_from_env()
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert sysset.get("openai_base_url") == _OTHER["openai_base_url"]
    assert sysset.get("openai_api_key") is None
    assert sysset.get(keys.KEY_TARGET_FIELD) is None
    assert sysset.get("credential_seed_version") is None
    assert keys.resolve_api_key("openai", None, system_settings=sysset) is None


def test_seed_system_settings_once_refuses_key_without_target_under_lock():
    """中央キーを入れる書き込みは、lock の中で決めた印を必ず伴う（印を決められなければ何も書かない）。"""
    from sherpa import keys
    with pytest.raises(ValueError):
        store.seed_system_settings_once({"openai_api_key": _OLD_KEY}, guard_key="env_seed_version")
    with pytest.raises(ValueError):
        store.seed_system_settings_once({"openai_api_key": _OLD_KEY, keys.KEY_TARGET_FIELD: "t"},
                                        guard_key="env_seed_version", key_target=lambda stored: "t")
    applied, conflicts = store.seed_system_settings_once(
        {"openai_api_key": _OLD_KEY, "env_seed_version": 1}, guard_key="env_seed_version",
        key_target=lambda stored: None)
    assert (applied, conflicts) == ({}, {})
    store._invalidate_system_settings_cache()
    assert store.get_system_settings() == {}


@pytest.mark.parametrize("bad", ["/", " // "])
def test_env_slash_only_base_url_does_not_seed_key_nor_markers(admin, monkeypatch, bad):
    """`OPENAI_BASE_URL` が / だけなら不正として扱い、キーも本家の印も完了の印も入れない。"""
    from sherpa import keys, llm
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, "OPENAI_BASE_URL": bad})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") is None
        assert sysset.get(keys.KEY_TARGET_FIELD) is None
        assert sysset.get("credential_seed_version") is None
        assert sysset.get("openai_endpoint_seed_version") is None
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


@pytest.mark.parametrize("bad", ["/", "  //  "])
def test_put_slash_only_base_url_is_rejected(admin, bad):
    r = _put(admin, {"openai_endpoint_kind": "custom", "openai_base_url": bad})
    assert r.status_code == 422, r.text
    assert store.get_system_settings().get("openai_base_url") is None


def test_env_key_replaces_stale_target_left_without_key(admin, monkeypatch):
    """キーと完了の印が無く接続先 A の印だけが残る DB に env から接続先 B とキーを取り込むと、印は B に置き換わり、
    A を指定した接続テストはそのキーを送らない。"""
    from sherpa import keys, llm
    from sherpa.ingest import graph_extract
    a = {"openai_endpoint_kind": "custom", "openai_base_url": "https://a.example.com/v1"}
    _insert_raw_setting(keys.KEY_TARGET_FIELD, keys.openai_key_target(a))
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _NEW_KEY, "OPENAI_BASE_URL": _OTHER["openai_base_url"],
                                           "SHERPA_OPENAI_ENDPOINT_KIND": "custom"})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") == _NEW_KEY
        assert sysset.get(keys.KEY_TARGET_FIELD) == keys.openai_key_target(_OTHER)
        probes = []
        monkeypatch.setattr(graph_extract, "_probe",
                            lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
        r = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai", **a})
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is False
        assert probes == []
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_put_key_only_on_slash_only_saved_base_url_is_rejected(admin, admin_uid):
    """保存済みの接続先が / だけ（種別 custom）のときにキーだけを保存すると、向け先を決められないので 422 でキーは保存しない。"""
    from sherpa import keys
    _insert_raw_setting("openai_endpoint_kind", "custom")
    _insert_raw_setting("openai_base_url", "/")
    store._invalidate_system_settings_cache()
    r = _put(admin, {"openai_api_key": _NEW_KEY})
    assert r.status_code == 422, r.text
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert sysset.get("openai_api_key") is None
    assert sysset.get(keys.KEY_TARGET_FIELD) is None
    row = _last_settings_audit(admin_uid)
    assert (row["outcome"], row["reason"]) == ("deny", "key_target_undetermined")
    assert _NEW_KEY not in repr(dict(row))


def test_target_left_without_key_is_never_usable(admin):
    """キーが無く印だけが残る行は、どの接続先へもキーを使えるとは判定されない。"""
    from sherpa import keys
    _insert_raw_setting(keys.KEY_TARGET_FIELD, keys.openai_key_target({}))
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
    assert keys.resolve_api_key("openai", None, system_settings={**sysset, **_OTHER}) is None


_INVALID_SAVED_ENDPOINTS = [
    {"openai_endpoint_kind": "azure"},
    {"openai_endpoint_kind": "custom", "openai_base_url": "http://other.example.com/v1"},
    {"openai_endpoint_kind": "custom", "openai_base_url": "https://u:p@other.example.com/v1"},
]
_INVALID_IDS = ["azure-no-url", "http", "userinfo"]


@pytest.mark.parametrize("endpoint", _INVALID_SAVED_ENDPOINTS, ids=_INVALID_IDS)
def test_put_key_on_invalid_saved_endpoint_is_rejected(admin, admin_uid, endpoint):
    """保存の側で通らない接続先が保存されているとき、キーだけの保存は向け先を決められないので 422 でキーは保存しない。"""
    from sherpa import keys
    for k, v in endpoint.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    r = _put(admin, {"openai_api_key": _NEW_KEY})
    assert r.status_code == 422, r.text
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert sysset.get("openai_api_key") is None and sysset.get(keys.KEY_TARGET_FIELD) is None
    assert (_last_settings_audit(admin_uid)["reason"]) == "key_target_undetermined"


@pytest.mark.parametrize("endpoint", _INVALID_SAVED_ENDPOINTS, ids=_INVALID_IDS)
def test_saved_key_on_invalid_saved_endpoint_is_not_sent(admin, monkeypatch, endpoint):
    """印の無いキーが保存済みで接続先が不正な保存値なら、キーを返さず、管理画面の接続テストは入力エラーを出して送らない。"""
    from sherpa import keys
    from sherpa.ingest import graph_extract
    for k, v in {"openai_api_key": _OLD_KEY, **endpoint}.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    sysset = store.get_system_settings()
    assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
    r = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai"})
    assert r.status_code == 422, r.text
    assert probes == []


@pytest.mark.parametrize("saved, env", [
    ({"openai_endpoint_kind": "custom", "openai_base_url": "https://saved.example.com/v1"}, {}),
    ({"openai_endpoint_kind": "custom", "openai_base_url": "https://saved.example.com/v1",
      "openai_auth_header": "api-key"},
     {"OPENAI_BASE_URL": "https://saved.example.com/v1", "SHERPA_OPENAI_ENDPOINT_KIND": "custom"}),
], ids=["key-only-env-vs-saved-custom", "auth-header-default-vs-saved-api-key"])
def test_env_key_whose_implied_endpoint_differs_from_saved_is_not_seeded(admin, monkeypatch, caplog, saved, env):
    """env が示す接続先（指定の無い項目は既定）と実際に効く接続先の印が違えば、env のキーを取り込まない（警告は項目の名前だけ）。"""
    from sherpa import keys, llm
    from sherpa.startup import env_seed
    monkeypatch.setattr(env_seed, "_last_key_seed_hold", None)
    try:
        assert _put(admin, saved).status_code == 200
        with caplog.at_level(logging.WARNING, logger="sherpa"):
            _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, **env})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") is None
        assert sysset.get("credential_seed_version") is None
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
        held = [r.getMessage() for r in caplog.records if "OPENAI_API_KEY を向ける接続先" in r.getMessage()]
        assert len(held) == 1
        assert _OLD_KEY not in held[0] and "saved.example.com" not in held[0]
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


@pytest.mark.parametrize("env, item", [
    ({"SHERPA_OPENAI_ENDPOINT_KIND": "openai", "OPENAI_BASE_URL": "https://gateway.example.com/v1"}, "OPENAI_BASE_URL"),
    ({"SHERPA_OPENAI_AUTH_HEADER": "api-key"}, "SHERPA_OPENAI_AUTH_HEADER"),
], ids=["url-cancelled-by-openai-kind", "auth-header-alone"])
def test_env_key_whose_explicit_endpoint_item_is_cancelled_is_not_seeded(admin, monkeypatch, caplog, env, item):
    """env が明示した URL・認証ヘッダが種別で打ち消され実効の値と違えば、印が一致しても env のキーを取り込まない。"""
    from sherpa import keys, llm
    from sherpa.startup import env_seed
    monkeypatch.setattr(env_seed, "_last_key_seed_hold", None)
    try:
        with caplog.at_level(logging.WARNING, logger="sherpa"):
            _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY, **env})
        sysset = store.get_system_settings()
        assert sysset.get("openai_api_key") is None
        assert sysset.get("credential_seed_version") is None
        assert keys.resolve_api_key("openai", None, system_settings=sysset) is None
        held = [r.getMessage() for r in caplog.records if "OPENAI_API_KEY を向ける接続先" in r.getMessage()]
        assert len(held) == 1 and item in held[0]
        assert _OLD_KEY not in held[0] and "gateway.example.com" not in held[0]
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


def test_settings_test_codex_on_azure_without_url_reports_invalid_endpoint(admin, monkeypatch):
    """種別 azure・URL なし・中央キーあり・サンドボックス有効の Codex の接続テストは、キー未設定でなく接続先の不正を出して送らない。"""
    from sherpa.ingest import graph_extract
    for k, v in {"openai_api_key": _OLD_KEY, "openai_endpoint_kind": "azure"}.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
    r = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "codex"})
    assert r.status_code == 422, r.text
    assert probes == []


def test_env_key_only_with_no_saved_endpoint_is_seeded_for_default(admin, monkeypatch):
    """env がキーだけで保存済みの接続先も無ければ、本家向けとして今どおり取り込む。"""
    from sherpa import keys, llm
    try:
        _startup_seed(admin, monkeypatch, {"OPENAI_API_KEY": _OLD_KEY})
        sysset = store.get_system_settings()
        assert sysset.get(keys.KEY_TARGET_FIELD) == keys.openai_key_target({})
        assert keys.resolve_api_key("openai", None, system_settings=sysset) == _OLD_KEY
    finally:
        llm.set_openai_endpoint_seed_blocked(None)


# ===== store.seed_system_settings_once（実 DB での意味論） =====

def test_seed_system_settings_once_inserts_when_absent_and_never_overwrites():
    """未設定は INSERT され、既存値は上書きせず conflicts に現在値を返す。マーカー確認後に管理者が先に
    入れた値も上書きしない（マーカー自体は新規なので書ける）。"""
    from sherpa import keys
    secret = frozenset({"openai_api_key"})
    def target(stored):
        return "target-1"
    applied1, conflicts1 = store.seed_system_settings_once(
        {"openai_api_key": "sk-first-seed"}, guard_key="env_seed_version", secret_keys=secret, key_target=target)
    assert applied1 == {"openai_api_key": "sk-first-seed", keys.KEY_TARGET_FIELD: "target-1"} and conflicts1 == {}
    assert store.get_system_settings()["openai_api_key"] == "sk-first-seed"

    applied2, conflicts2 = store.seed_system_settings_once(
        {"openai_api_key": "sk-would-clobber"}, guard_key="env_seed_version", secret_keys=secret, key_target=target)
    assert applied2 == {} and conflicts2 == {"openai_api_key": "sk-first-seed"}
    assert store.get_system_settings()["openai_api_key"] == "sk-first-seed"

    _clear_system_settings()
    store.set_system_settings("admin-uid", {"openai_api_key": "sk-admin-entered"}, secret_keys=secret)
    applied, conflicts = store.seed_system_settings_once(
        {"openai_api_key": "sk-env-value", "env_seed_version": 1}, guard_key="env_seed_version",
        secret_keys=secret, key_target=target)
    assert applied == {"env_seed_version": 1}
    assert conflicts["openai_api_key"] == "sk-admin-entered"
    assert store.get_system_settings()["openai_api_key"] == "sk-admin-entered"


def test_seed_system_settings_once_does_not_reinsert_key_deleted_after_marker_set():
    """マーカーが既にあり、キー自体は無い（管理者が削除した）状態では、キー単体の挿入も起きない。"""
    store.set_system_settings("admin-uid", {"env_seed_version": 1})
    applied, conflicts = store.seed_system_settings_once(
        {"openai_api_key": "sk-old-env-value"}, guard_key="env_seed_version",
        secret_keys=frozenset({"openai_api_key"}), key_target=lambda stored: "target-1")
    assert applied == {}
    assert conflicts == {"openai_api_key": None}
    assert store.get_system_settings().get("openai_api_key") is None


_UNSENDABLE_SAVED_ENDPOINTS = [
    {"openai_base_url": "https://u:p@api.openai.com/v1"},
    {"openai_base_url": "https://api.openai.com:invalid/v1"},
    {"openai_endpoint_kind": "bogus"},
]
_UNSENDABLE_IDS = ["default-host-userinfo", "default-host-bad-port", "unknown-kind"]


@pytest.mark.parametrize("endpoint", _UNSENDABLE_SAVED_ENDPOINTS, ids=_UNSENDABLE_IDS)
def test_probe_save_and_resolve_refuse_unsendable_saved_endpoint(admin, admin_uid, monkeypatch, endpoint):
    """キーを送れない保存済みの接続先は、接続テスト（キー入力あり）・キーだけの保存・通常の実行のどれもが不正として扱う。"""
    from sherpa import keys
    from sherpa.ingest import graph_extract
    for k, v in {"openai_api_key": _OLD_KEY, "openai_endpoint_seed_version": 1, **endpoint}.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    assert keys.resolve_api_key("openai", None, system_settings=store.get_system_settings()) is None
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])

    probe = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai", "openai_api_key": _NEW_KEY})
    assert probe.status_code == 422, probe.text
    assert probes == []
    rows = store.list_audit(action="openai_endpoint.tested", actor=admin_uid, limit=5)
    assert all(r["outcome"] != "success" for r in rows)
    assert _put(admin, {"openai_api_key": _NEW_KEY}).status_code == 422
    assert _last_settings_audit(admin_uid)["reason"] == "key_target_undetermined"


# ===== 接続先の判定（keys.openai_key_target）を管理画面の接続テスト・Codex・保存でもそろえる =====

_UNSENDABLE_OR_INCOMPLETE = [*_UNSENDABLE_SAVED_ENDPOINTS, {"openai_endpoint_kind": "azure"}]
_UNSENDABLE_OR_INCOMPLETE_IDS = [*_UNSENDABLE_IDS, "azure-no-url"]


@pytest.mark.parametrize("endpoint", _UNSENDABLE_OR_INCOMPLETE, ids=_UNSENDABLE_OR_INCOMPLETE_IDS)
def test_settings_test_openai_with_typed_key_does_not_probe_invalid_saved_endpoint(admin, monkeypatch, endpoint):
    """保存済みの接続先が不正なら、管理画面の接続テストは入力中のキーを縮退先へ送らず入力エラーを返す。"""
    from sherpa.ingest import graph_extract
    for k, v in endpoint.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
    r = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai"})
    assert r.status_code == 422, r.text
    assert probes == []


@pytest.mark.parametrize("endpoint", _UNSENDABLE_SAVED_ENDPOINTS, ids=_UNSENDABLE_IDS)
def test_settings_test_codex_on_invalid_endpoint_inferred_as_default_reports_invalid(admin, monkeypatch, endpoint):
    """種別が本家に倒れる不正な接続先でも、Codex の接続テストは本家として login status を見ず入力エラーを返す。"""
    from sherpa.ingest import graph_extract
    for k, v in endpoint.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
    r = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "codex"})
    assert r.status_code == 422, r.text
    assert probes == []


@pytest.mark.parametrize("saved, change", [
    ({"openai_endpoint_kind": "openai", "openai_base_url": "/"}, {"openai_endpoint_kind": None}),
    ({"openai_base_url": "https://u:p@api.openai.com/v1"}, {"openai_endpoint_kind": "azure"}),
    ({"openai_endpoint_kind": "bogus", "openai_base_url": "https://gw.example.com/v1"},
     {"openai_base_url": "https://other.example.com/v1"}),
    ({"openai_endpoint_kind": "bogus", "openai_base_url": "https://gw.example.com/v1"},
     {"openai_auth_header": "api-key"}),
    ({"openai_base_url": "https://u:p@api.openai.com/v1"}, {"openai_auth_header": "api-key", "openai_api_key": ""}),
], ids=["unset-kind-leaves-slash", "azure-on-userinfo-url", "url-under-unknown-kind", "header-under-unknown-kind",
        "header-and-key-clear-on-userinfo-url"])
def test_put_endpoint_change_to_invalid_target_without_central_key_is_rejected(admin, admin_uid, saved, change):
    """中央キーが無くても、保存後の接続先がキーを送れない組み合わせになる保存は 422 にし、拒否を監査して DB を変えない。"""
    for k, v in saved.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    before = store.get_system_settings()
    r = _put(admin, dict(change))
    assert r.status_code == 422, r.text
    assert "接続先の設定が不正" in r.json()["detail"]
    store._invalidate_system_settings_cache()
    assert store.get_system_settings() == before
    row = _last_settings_audit(admin_uid)
    assert (row["outcome"], row["reason"]) == ("deny", "endpoint_invalid")
    assert "gw.example.com" not in repr(dict(row)) and "other.example.com" not in repr(dict(row))


@pytest.mark.parametrize("saved, change", [
    ({}, {"openai_endpoint_kind": "openai"}),
    ({}, {"openai_endpoint_kind": "azure", "openai_base_url": "https://res.openai.azure.com/openai/v1",
          "openai_auth_header": "api-key"}),
    ({}, dict(_OTHER)),
    (dict(_OTHER), {"openai_endpoint_kind": None}),
    ({"openai_endpoint_kind": "openai", "openai_base_url": "/"}, {"openai_base_url": None}),
], ids=["default", "azure", "custom", "unset-kind-on-custom-url", "clear-leftover-url-on-default"])
def test_put_and_probe_valid_endpoint_without_central_key_still_pass(admin, monkeypatch, saved, change):
    """正しい接続先（本家・Azure・custom・種別の明示の解除）の保存と、管理画面の接続テストは今までどおり通る。"""
    from sherpa import keys
    from sherpa.ingest import graph_extract
    for k, v in saved.items():
        _insert_raw_setting(k, v)
    store._invalidate_system_settings_cache()
    r = _put(admin, dict(change))
    assert r.status_code == 200, r.text
    store._invalidate_system_settings_cache()
    assert keys.openai_key_target(store.get_system_settings()) is not None
    probes = []
    monkeypatch.setattr(graph_extract, "_probe", lambda cfg, timeout=None: (probes.append(cfg["key"]), (True, "ok"))[1])
    rejected = admin.put("/settings", json={"openai_api_key": _NEW_KEY})
    assert rejected.status_code == 422 and probes == []
    probe = admin.post("/admin/settings/openai-endpoint-test", json={"provider": "openai", "openai_api_key": _NEW_KEY})
    assert probe.status_code == 200, probe.text
    assert probe.json()["ok"] is True and probes == [_NEW_KEY], probe.json()
