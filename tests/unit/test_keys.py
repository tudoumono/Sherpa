"""`sherpa.keys` 単体テスト。

`resolve_api_key`/`resolve_ollama_url`/`personal_keys_allowed`/`selected_cloud_provider` の
解決順序（A6 個人キー許可・A7 クラウドプロバイダ排他選択）を、`store.get_system_settings` を
monkeypatch した hermetic な状態で固定する（unit 共通 fixture の既定 `personal_api_keys_allowed=True`
は各テストで明示的に上書きする＝A6 実際の既定値 false を含めて検証する）。
"""
from __future__ import annotations

import pytest

from sherpa import keys


def _sys(monkeypatch, value):
    monkeypatch.setattr("sherpa.store.get_system_settings", lambda: value)


# ---- selected_cloud_provider ----

def test_selected_cloud_provider_defaults_to_openai_when_unset(monkeypatch):
    _sys(monkeypatch, {})
    assert keys.selected_cloud_provider() == "openai"


def test_selected_cloud_provider_normalizes_case_and_whitespace(monkeypatch):
    _sys(monkeypatch, {"cloud_provider": " OpenAI "})
    assert keys.selected_cloud_provider() == "openai"


def test_selected_cloud_provider_falls_back_to_default_for_unknown_value(monkeypatch):
    """壊れた設定（未知の provider 名）で全滅させない＝既定 openai へ倒す。"""
    _sys(monkeypatch, {"cloud_provider": "not-a-real-provider"})
    assert keys.selected_cloud_provider() == "openai"


def test_selected_cloud_provider_accepts_explicit_system_settings_dict():
    """呼び出し側が system_settings を明示的に渡した場合は store を読まない（引数優先）。"""
    assert keys.selected_cloud_provider({"cloud_provider": "not-a-real-provider"}) == "openai"


def test_selected_cloud_provider_strict_raises_for_unknown_value(monkeypatch):
    """黙ったプロバイダ切替の是正: 非空の不正値（env 誤記・旧データ等）は `strict=True` では
    黙って既定へ倒さない。"""
    _sys(monkeypatch, {"cloud_provider": "not-a-real-provider"})
    with pytest.raises(keys.InvalidCloudProviderConfigError, match="not-a-real-provider"):
        keys.selected_cloud_provider(strict=True)


def test_selected_cloud_provider_strict_allows_unset(monkeypatch):
    """未設定（空）は `strict=True` でも既定へ倒す＝正当な既定でエラーにはしない。"""
    _sys(monkeypatch, {})
    assert keys.selected_cloud_provider(strict=True) == "openai"


def test_selected_cloud_provider_strict_rejects_falsy_non_string(monkeypatch):
    """`False`/`0`/`[]`/`{}` は truthiness で「未設定」に化けず、strict では拒否する
    （黙って既定 openai のキーが返ると、意図しない課金の温床になるため）。"""
    for bad in (False, 0, [], {}):
        _sys(monkeypatch, {"cloud_provider": bad})
        with pytest.raises(keys.InvalidCloudProviderConfigError, match=r"cloud_provider"):
            keys.selected_cloud_provider(strict=True)


def test_selected_cloud_provider_non_strict_falsy_non_string_defaults(monkeypatch):
    """非 strict は従来どおり、非文字列の破損値でも既定 openai へ倒して動き続ける。"""
    for bad in (False, 0, [], {}):
        _sys(monkeypatch, {"cloud_provider": bad})
        assert keys.selected_cloud_provider() == "openai"


# ---- cloud_provider_explicitly_selected（FBK-1・fail-loud の境界判定） ----

def test_cloud_provider_explicitly_selected_false_when_key_absent(monkeypatch):
    """クラウドを一度も選んでいない構成（`cloud_provider` キー自体が無い）は偽——Ollama 専用
    デプロイの auto フォールバックを維持する側。"""
    _sys(monkeypatch, {})
    assert keys.cloud_provider_explicitly_selected() is False


def test_cloud_provider_explicitly_selected_false_when_value_is_none_or_blank(monkeypatch):
    """`None`／空文字／空白のみは「明示選択」に数えない（既定 openai への読み替えと同じ扱い）。"""
    for blank in (None, "", "   "):
        _sys(monkeypatch, {"cloud_provider": blank})
        assert keys.cloud_provider_explicitly_selected() is False


def test_cloud_provider_explicitly_selected_true_even_when_value_equals_default(monkeypatch):
    """既定と同じ文字列（"openai"）でも、生の保存値があれば明示選択扱い（admin が実際に PUT した
    値かどうかは値の中身では判定できない＝raw の有無だけを見る）。"""
    _sys(monkeypatch, {"cloud_provider": "openai"})
    assert keys.cloud_provider_explicitly_selected() is True


def test_cloud_provider_explicitly_selected_true_for_other_explicit_values(monkeypatch):
    for value in ("not-a-real-provider",):
        _sys(monkeypatch, {"cloud_provider": value})
        assert keys.cloud_provider_explicitly_selected() is True


def test_cloud_provider_explicitly_selected_true_for_non_string_garbage(monkeypatch):
    """非文字列の破損値（`False`/`0`/`[]`/`{}`）も「何か保存されている」扱い（値の妥当性検証は
    `selected_cloud_provider(strict=...)` 側の責務・ここでは fail-loud 境界の判定のみ行う）。"""
    for bad in (False, 0, [], {}):
        _sys(monkeypatch, {"cloud_provider": bad})
        assert keys.cloud_provider_explicitly_selected() is True


# ---- personal_keys_allowed ----

def test_personal_keys_allowed_defaults_false(monkeypatch):
    _sys(monkeypatch, {})
    assert keys.personal_keys_allowed() is False


def test_personal_keys_disabled_even_when_legacy_setting_is_true(monkeypatch):
    _sys(monkeypatch, {"personal_api_keys_allowed": True})
    assert keys.personal_keys_allowed() is False


# ---- resolve_api_key: 基本の解決順序 ----

def test_resolve_api_key_none_when_nothing_configured(monkeypatch):
    _sys(monkeypatch, {})
    assert keys.resolve_api_key("openai", {}) is None
    assert keys.resolve_api_key("openai", None) is None


def test_resolve_api_key_uses_central_when_personal_disabled(monkeypatch):
    """A6 既定（personal_api_keys_allowed=false）: 個人キーがあっても無視し、中央のキーを使う。"""
    _sys(monkeypatch, {"openai_api_key": "central-key"})
    assert keys.resolve_api_key("openai", {"openai_api_key": "personal-key"}) == "central-key"


def test_resolve_api_key_ignores_personal_when_disabled_and_no_central(monkeypatch):
    """個人キーはあるが許可 OFF・中央キーも無い＝None（黙って個人キーへは倒れない）。"""
    _sys(monkeypatch, {})
    assert keys.resolve_api_key("openai", {"openai_api_key": "personal-key"}) is None


def test_resolve_api_key_blocks_legacy_personal_key(monkeypatch):
    """旧個人キーがあれば中央キーへの自動切り替えを拒否する。"""
    _sys(monkeypatch, {"personal_api_keys_allowed": True, "openai_api_key": "central-key"})
    assert keys.resolve_api_key("openai", {"openai_api_key": "personal-key"}) is None


def test_resolve_api_key_falls_back_to_central_when_allowed_but_no_personal_value(monkeypatch):
    """A6 ON でも、このユーザーが個人キーを入れていなければ中央のキーを使う。"""
    _sys(monkeypatch, {"personal_api_keys_allowed": True, "openai_api_key": "central-key"})
    assert keys.resolve_api_key("openai", {}) == "central-key"


def test_resolve_api_key_empty_string_personal_value_does_not_win(monkeypatch):
    """個人キーが空文字（未設定相当）なら中央へフォールバックする。"""
    _sys(monkeypatch, {"personal_api_keys_allowed": True, "openai_api_key": "central-key"})
    assert keys.resolve_api_key("openai", {"openai_api_key": ""}) == "central-key"


def test_resolve_api_key_unknown_provider_raises():
    import pytest
    with pytest.raises(ValueError):
        keys.resolve_api_key("gemini", {})


# ---- resolve_api_key: キーを向けた接続先 ----

_CUSTOM = {"openai_endpoint_kind": "custom", "openai_base_url": "https://other.example.com/v1"}


def test_resolve_api_key_withholds_central_key_bound_to_another_target(monkeypatch):
    """本家に向けて保存した中央キーは、保存の道を通らずに接続先だけが変わっていても新しい接続先へ返さない。"""
    bound = keys.openai_key_target({})
    _sys(monkeypatch, {"openai_api_key": "central-key", keys.KEY_TARGET_FIELD: bound, **_CUSTOM})
    assert keys.resolve_api_key("openai", None) is None
    _sys(monkeypatch, {"openai_api_key": "central-key", keys.KEY_TARGET_FIELD: bound})
    assert keys.resolve_api_key("openai", None) == "central-key"


def test_resolve_api_key_central_key_without_target_is_for_current_target(monkeypatch):
    """接続先の印が無い保存済みのキーは、今の接続先に向けたものとして使う。"""
    _sys(monkeypatch, {"openai_api_key": "central-key", **_CUSTOM})
    assert keys.resolve_api_key("openai", None) == "central-key"


_UNDETERMINED = {"openai_endpoint_kind": "custom", "openai_base_url": "/"}


@pytest.mark.parametrize("target_settings", [{}, _CUSTOM, _UNDETERMINED])
def test_key_usable_for_unknown_bound_target_is_false(target_settings):
    assert keys.key_usable_for(None, target_settings) is False


@pytest.mark.parametrize("bound", [None, "x", keys.openai_key_target({})])
def test_key_usable_for_undetermined_target_is_false(bound):
    assert keys.openai_key_target(_UNDETERMINED) is None
    assert keys.key_usable_for(bound, _UNDETERMINED) is False


def test_resolve_api_key_central_key_on_undetermined_target_is_none(monkeypatch):
    """向け先を決められない保存値では、印の無い中央キーも返さない。"""
    _sys(monkeypatch, {"openai_api_key": "central-key", **_UNDETERMINED})
    assert keys.resolve_api_key("openai", None) is None


def test_central_key_on_undetermined_target_does_not_switch_to_local(monkeypatch):
    """向け先を決められない保存値で中央キーを返さなくても、キーの有無で選ぶ提供元はローカルへ切り替えない。"""
    from sherpa import agent_constructs, llm
    monkeypatch.setenv("CODEX_HOME", "/nonexistent-codex-home")
    sys_s = {"openai_api_key": "central-key", **_UNDETERMINED}
    assert keys.resolve_api_key("openai", None, system_settings=sys_s) is None
    assert keys.central_key_on_invalid_endpoint(sys_s) is True
    assert agent_constructs.codex_model_provider({}, system_settings=sys_s) == "openai"
    assert llm.resolve_auto_provider(None, system_settings=sys_s) == "openai"
    assert keys.central_key_on_invalid_endpoint(dict(_UNDETERMINED)) is False
    assert agent_constructs.codex_model_provider({}, system_settings=dict(_UNDETERMINED)) == "ollama"


@pytest.mark.parametrize("endpoint", [
    {"openai_endpoint_kind": "azure"},
    {"openai_endpoint_kind": "custom", "openai_auth_header": "api-key"},
    {"openai_endpoint_kind": "custom", "openai_base_url": "http://other.example.com/v1"},
    {"openai_endpoint_kind": "custom", "openai_base_url": "https://u:p@other.example.com/v1"},
    {"openai_endpoint_kind": "custom", "openai_base_url": "https://other.example.com/v1?x=1"},
    {"openai_base_url": "http://other.example.com/v1"},
    {"openai_base_url": "https://u:p@api.openai.com/v1"},
    {"openai_base_url": "https://api.openai.com:invalid/v1"},
], ids=["azure-no-url", "custom-no-url", "http", "userinfo", "query", "inferred-http",
        "inferred-default-userinfo", "inferred-default-bad-port"])
def test_invalid_endpoint_has_no_key_target_and_central_key_is_withheld(endpoint):
    """保存の側で通らない接続先（本家以外で URL が無い・許されない URL）では印を決めず、中央キーを返さず「接続先の不正」とする。"""
    sys_s = {"openai_api_key": "central-key", **endpoint}
    assert keys.openai_key_target(endpoint) is None
    assert keys.resolve_api_key("openai", None, system_settings=sys_s) is None
    assert keys.central_key_on_invalid_endpoint(sys_s) is True


@pytest.mark.parametrize("leftover", ["/", "http://old.example.com/v1"])
def test_explicit_default_kind_ignores_leftover_base_url(leftover):
    """種別を本家と明示したときは使わない URL の残りを見ず、本家向けの中央キーを使える。"""
    sys_s = {"openai_endpoint_kind": "openai", "openai_base_url": leftover, "openai_api_key": "central-key",
             "personal_api_keys_allowed": True}
    assert keys.openai_key_target(sys_s) == keys.personal_key_target()
    assert keys.resolve_api_key("openai", None, system_settings=sys_s) == "central-key"
    assert keys.personal_keys_usable(sys_s) is False


def test_key_target_updates_refuse_key_with_undetermined_target():
    from sherpa import store
    with pytest.raises(store.OpenAIEndpointSettingsConflict) as e:
        store.openai_key_target_updates(dict(_UNDETERMINED), {"openai_api_key": "new-key"})
    assert e.value.audit_reason == "key_target_undetermined"


def test_key_target_updates_give_the_effective_settings_the_saved_key():
    """保存前の検証が重ねる印は保存と同じ判定: 接続先と新しいキーを同時に入れればそのキーが返り、キーが無ければ拒む。"""
    from sherpa import store
    saved = {"openai_api_key": "old-key", keys.KEY_TARGET_FIELD: keys.openai_key_target({})}
    updates = {**_CUSTOM, "openai_api_key": "new-key"}
    effective = {**saved, **updates, **store.openai_key_target_updates(saved, updates)}
    assert keys.resolve_api_key("openai", None, system_settings=effective) == "new-key"
    with pytest.raises(store.OpenAIEndpointSettingsConflict) as e:
        store.openai_key_target_updates(saved, dict(_CUSTOM))
    assert e.value.audit_reason == "key_required_for_changed_target"


def test_resolve_api_key_personal_key_is_not_sent_to_non_default_target(monkeypatch):
    """旧個人キーがあれば中央の接続先が本家以外でも自動で切り替えない。"""
    _sys(monkeypatch, {"personal_api_keys_allowed": True, "openai_api_key": "central-key", **_CUSTOM})
    assert keys.resolve_api_key("openai", {"openai_api_key": "personal-key"}) is None
    _sys(monkeypatch, {"personal_api_keys_allowed": True, **_CUSTOM})
    assert keys.resolve_api_key("openai", {"openai_api_key": "personal-key"}) is None


# ---- resolve_api_key: A7（クラウドプロバイダ） ----


def test_resolve_api_key_strict_raises_for_invalid_cloud_provider(monkeypatch):
    """課金プロバイダ解決に至る経路（グラフ抽出・埋め込み・intent 分類・VLM 等）は `strict=True`
    を渡す＝`cloud_provider` が非空の不正値のとき、黙って既定（openai）へ倒れたキーで実送信しない。
    `strict=False`（既定）は表示/診断など読み取り専用の呼び出しを壊れた設定でも動かし続ける。"""
    _sys(monkeypatch, {"personal_api_keys_allowed": True, "cloud_provider": "not-a-real-provider",
                       "openai_api_key": "central-openai"})
    with pytest.raises(keys.InvalidCloudProviderConfigError, match="not-a-real-provider"):
        keys.resolve_api_key("openai", {}, strict=True)
    # 非strict（既定）は従来どおり openai へ倒れた上で解決される（表示/診断は動き続ける）。
    assert keys.resolve_api_key("openai", {}) == "central-openai"


# ---- resolve_ollama_url: A7 排他対象外・常時併用 ----

def test_resolve_ollama_url_builtin_default_when_nothing_set(monkeypatch):
    _sys(monkeypatch, {})
    assert keys.resolve_ollama_url({}) == "http://localhost:11434"
    assert keys.resolve_ollama_url(None) == "http://localhost:11434"


def test_resolve_ollama_url_central_overrides_builtin_default(monkeypatch):
    _sys(monkeypatch, {"ollama_url": "http://central-ollama:11434"})
    assert keys.resolve_ollama_url({}) == "http://central-ollama:11434"


def test_resolve_ollama_url_personal_overrides_central(monkeypatch):
    _sys(monkeypatch, {"ollama_url": "http://central-ollama:11434"})
    assert keys.resolve_ollama_url({"ollama_url": "http://personal-ollama:11434"}) == "http://personal-ollama:11434"


def test_resolve_ollama_url_not_gated_by_a7_cloud_provider_selection(monkeypatch):
    """閉じたプロバイダの保存値が残っていても Ollama は常に使える（排他対象外）。"""
    _sys(monkeypatch, {"cloud_provider": "gemini", "ollama_url": "http://central-ollama:11434"})
    assert keys.resolve_ollama_url({}) == "http://central-ollama:11434"


# ---- honest failure メッセージ ----

def test_no_central_key_message_is_non_empty_and_does_not_mention_env():
    assert keys.NO_CENTRAL_KEY_MESSAGE
    assert "env" not in keys.NO_CENTRAL_KEY_MESSAGE.lower()


def test_retired_personal_key_never_switches_to_central_or_ollama():
    from sherpa import llm
    system = {"personal_api_keys_allowed": True, "openai_api_key": "central-key"}
    user = {"openai_api_key": "personal-key"}
    assert keys.resolve_api_key("openai", user, system) is None
    assert llm.resolve_auto_provider(user, system_settings=system) is None
    assert llm.resolve_auto_provider(user, system_settings={**system, "openai_api_key": None}) is None
