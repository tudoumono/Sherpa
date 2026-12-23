"""検索データの埋め込み先を外す保存は、次回用モデルの選択とは分ける。"""
import pytest
from fastapi import HTTPException

from sherpa.publication import references


def _data():
    return {
        "live": {"slot": "A", "settings": {"provider": "azure", "model": "first"}},
        "standby": {"slot": "B", "settings": {"provider": "ollama", "url": "http://local:11434",
                                             "model": "other"}},
    }


def test_next_model_can_change_but_in_use_model_and_connection_cannot_disappear():
    data = _data()
    before = {"ollama_embed_url": "http://local:11434",
              "openai_endpoint_kind": "azure", "openai_base_url": "https://example.openai.azure.com",
              "openai_api_key": "example"}
    references.validate(data, before, {"embed_provider": "ollama", "embed_dim": 1024})
    references.validate(data, before, {"openai_api_key": "updated"})
    for update in [{"ollama_embed_url": "http://other:11434"}, {"openai_api_key": ""},
                   {"openai_endpoint_kind": "openai"}]:
        with pytest.raises(HTTPException) as exc:
            references.validate(data, before, update)
        assert exc.value.status_code == 409


def test_same_model_on_other_connection_does_not_keep_standby_alive():
    data = _data()
    model = {"name": "other", "embed": True}
    reg = {"cloud": {"models": [{"name": "first", "embed": True}, model]},
           "http://local:11434": {"models": [model]}}
    references.validate(data, {}, {"ai_registry": reg})
    reg["http://local:11434"]["models"] = []
    with pytest.raises(HTTPException, match="待機中"):
        references.validate(data, {}, {"ai_registry": reg})


@pytest.mark.parametrize("slot, label", [("live", "公開中"), ("standby", "待機中")])
def test_infinity_model_is_protected_at_its_own_connection(slot, label):
    addr, other = "http://gpu.internal:7997", "http://gpu.internal:7998"
    data = {"live": None, "standby": None,
            slot: {"slot": "B", "settings": {"provider": "infinity", "url": addr, "model": "demo"}}}

    def registry(embed):
        return {url: {"kind": "infinity", "models": [{"name": "demo", "embed": on, "rerank": True}]}
                for url, on in ((addr, embed), (other, True))}

    before = {"ollama_allowlist": ["gpu.internal:7997"],
              "model_catalog": {"ollama": {"embed": {"allowed": ["demo", "local"], "default": "local"}}}}
    references.validate(data, before, {"ai_registry": registry(True)})
    # 同名の Ollama モデルを一覧から外す操作は、Infinity の検索データに影響しない。
    references.validate(data, before, {"model_catalog": {"ollama": {"embed": {"allowed": ["local"], "default": "local"}}}})
    for update in ({"ai_registry": registry(False)}, {"ai_registry": {}}, {"ollama_allowlist": []}):
        with pytest.raises(HTTPException, match=label) as exc:
            references.validate(data, before, update)
        assert exc.value.status_code == 409
