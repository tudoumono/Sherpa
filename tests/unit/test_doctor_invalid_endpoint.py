"""中央キーがあるのに接続先の保存値が不正なとき、`scripts/doctor_parts/` の診断が壊れた設定を正常と出さないことの単体テスト。

外部サービスには触れない（設定は system_settings の dict と `agent_constructs` の差し替えで決める）。
"""
from __future__ import annotations

import pytest

from scripts.doctor_parts import codex_checks, consumption
from test_doctor_checks import _REAL, _agent

_KEY_ON_INVALID_ENDPOINT = {"openai_api_key": _REAL, "openai_endpoint_kind": "azure", "openai_base_url": "/"}


def test_check_selected_provider_key_central_key_on_invalid_endpoint_is_endpoint_ng(monkeypatch):
    """使われていない扱いにせず、接続先の不正として NG にする。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _agent(monkeypatch, "simple")
    assert consumption._consumed_llm_purposes("openai", _KEY_ON_INVALID_ENDPOINT, []) == ["render", "embed"]
    r = consumption.check_selected_provider_key(dict(_KEY_ON_INVALID_ENDPOINT), [])
    assert r.status == "ng" and "接続先の設定が不正" in r.detail
    assert "sk-" not in r.detail


def test_second_path_truthy_central_key_on_invalid_endpoint():
    """実行時に OpenAI が選ばれる構成は、消費している扱いにする。"""
    assert consumption._second_path_truthy("openai", _KEY_ON_INVALID_ENDPOINT, []) is True


_PERSONAL_ON_AZURE = {"personal_api_keys_allowed": True, "openai_endpoint_kind": "azure",
                      "openai_base_url": "https://res.openai.azure.com/openai/v1"}
_HOLDER = {"agent": "ollama", "codex_model_provider": None, "search_helper": "",
           "has_openai_key": True, "ollama_url": None}


def test_personal_key_holders_on_non_default_endpoint_do_not_count(monkeypatch):
    """個人キーは本家に向けたもの。接続先が本家以外なら実行時と同じく使えないので、保有者がいても ok／消費扱いにしない。"""
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    _agent(monkeypatch, "openai")
    assert consumption._personal_key_holder_count("openai", _PERSONAL_ON_AZURE, [_HOLDER]) == 0
    assert consumption._second_path_truthy("openai", _PERSONAL_ON_AZURE, [_HOLDER]) is False
    r = consumption.check_selected_provider_key(dict(_PERSONAL_ON_AZURE), [_HOLDER])
    assert r.status == "ng" and "未設定" in r.detail
    assert consumption._personal_key_holder_count("openai", {"personal_api_keys_allowed": True}, [_HOLDER]) == 0


_UNSENDABLE_ENDPOINTS = [
    {"openai_base_url": "https://u:p@api.openai.com/v1"},
    {"openai_base_url": "https://api.openai.com:invalid/v1"},
    {"openai_endpoint_kind": "bogus"},
]
_UNSENDABLE_IDS = ["default-host-userinfo", "default-host-bad-port", "unknown-kind"]


@pytest.mark.parametrize("endpoint", _UNSENDABLE_ENDPOINTS, ids=_UNSENDABLE_IDS)
def test_doctor_and_runtime_agree_on_unsendable_endpoint(endpoint):
    """実行時がキーを送らない接続先は、doctor も接続先の不正として NG にする。"""
    from sherpa import keys
    sys_s = {"openai_endpoint_seed_version": 1, "openai_api_key": _REAL, **endpoint}
    assert keys.openai_key_target(sys_s) is None
    assert keys.resolve_api_key("openai", None, system_settings=sys_s) is None
    r = consumption._openai_endpoint_status(sys_s)
    assert r["status"] == "ng" and "接続先の設定が不正" in r["detail"]
    assert r["effective_sys_s"] is None
