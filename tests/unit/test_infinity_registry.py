"""Infinity の接続先の登録と用途別の割り当て。保存先と検索索引だけを差し替える。"""
import copy
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from sherpa.routers.extras import ai_registry as ai

LOCAL = "http://localhost:11434"
A, B = "http://gpu.internal:7997", "http://gpu.internal:7998"
REQUEST = SimpleNamespace(headers={})


@pytest.fixture
def saved(monkeypatch):
    state = {"ollama_url": LOCAL, "embed_provider": "ollama",
             "ollama_allowlist": ["gpu.internal:7997", "gpu.internal:7998"]}

    def write(uid, updates, secret_keys=None, expected=None):
        assert all(state.get(k) == v for k, v in expected.items())
        assert not updates.keys() - secret_keys
        for key, value in updates.items():
            state.pop(key, None)
            if value is not None:
                state[key] = copy.deepcopy(value)

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(ai, "_admin", lambda request: {"uid": "admin"})
    monkeypatch.setattr(ai, "_indices", lambda s: [])
    monkeypatch.setattr(ai.store, "get_system_settings", lambda **kw: copy.deepcopy(state))
    monkeypatch.setattr(ai.store, "set_system_settings", write)
    monkeypatch.setattr(ai.store, "list_worlds_db", lambda: [])
    monkeypatch.setattr(ai.store, "list_audit", lambda **kw: [])
    return state


def _view():
    return ai.get_ai(REQUEST)


def _put(connections):
    return ai.register(ai.Registry(revision=_view()["revision"], connections=connections), REQUEST)


def _use(purpose, connection="", model="", **kw):
    body = {"revision": _view()["revision"], "approved": True, **kw}
    return ai.use_model(ai.Choice(purpose=purpose, connection=connection, model=model, **body), REQUEST)


def _infinity(name, **uses):
    return {"name": name, "kind": "infinity", "models": [{"name": "demo/shared", **uses}]}


def _register_both():
    _put({**_view()["connections"], A: _infinity("検索用A", embed=True), B: _infinity("検索用B", embed=True, rerank=True)})


def _refused(status, call, *args, **kw):
    with pytest.raises(HTTPException) as exc:
        call(*args, **kw)
    assert exc.value.status_code == status
    return exc.value.detail


def test_same_model_on_two_ports_is_assigned_per_use_without_touching_current_search(saved):
    before = _view()
    _register_both()
    after = _view()
    assert {k: v for k, v in after["connections"].items() if k not in (A, B)} == before["connections"]
    assert after["connections"][A]["kind"] == "infinity" and after["assignments"] == {"embed": None, "rerank": None}
    current = {k: v for k, v in saved.items() if k != "ai_registry"}

    _use("embed", A, "demo/shared")
    _use("rerank", B, "demo/shared")
    view = _view()
    assert view["assignments"] == {"embed": [A, "demo/shared"], "rerank": [B, "demo/shared"]}
    assert view["embed"] == before["embed"] and view["embed"][0] == LOCAL
    assert {k: v for k, v in saved.items() if k not in ("ai_registry", "ai_assignments")} == current

    renamed = view["connections"]
    renamed[A]["name"] = "表示名を変更"
    _put(renamed)
    assert _view()["assignments"] == view["assignments"]

    _use("embed_reset")
    assert _view()["assignments"] == {"embed": None, "rerank": [B, "demo/shared"]}
    _use("rerank_reset")
    assert "ai_assignments" not in saved


def test_choosing_ollama_embedding_releases_only_the_infinity_embedding(saved, monkeypatch):
    _register_both()
    rows = _view()["connections"]
    rows[LOCAL]["models"].append({"name": "demo-embed", "embed": True})
    _put(rows)
    _use("embed", A, "demo/shared")
    _use("rerank", B, "demo/shared")
    before = copy.deepcopy(saved)

    def changed(*args, **kw):
        raise ai.SettingsChangedError

    with monkeypatch.context() as patch:
        patch.setattr(ai.store, "set_system_settings", changed)
        _refused(409, _use, "embed", LOCAL, "demo-embed")
    _refused(422, _use, "embed", LOCAL, "unregistered")
    assert saved == before

    writes = []
    write = ai.store.set_system_settings

    def record(uid, updates, secret_keys, expected):
        assert "ai_assignments" in secret_keys and "ai_assignments" in expected
        writes.append(updates)
        write(uid, updates, secret_keys=updates.keys(), expected=expected)

    monkeypatch.setattr(ai.store, "set_system_settings", record)
    _use("embed", LOCAL, "demo-embed")
    view = _view()
    assert view["embed"] == [LOCAL, "demo-embed"]
    assert view["assignments"] == {"embed": None, "rerank": [B, "demo/shared"]}
    assert len(writes) == 1 and {"ai_assignments", "model_catalog"} <= writes[0].keys()

    _use("rerank_reset")
    _use("embed", A, "demo/shared")
    _use("embed", LOCAL, "demo-embed")
    assert "ai_assignments" not in saved


def test_assigned_connection_and_model_cannot_be_removed_until_released(saved):
    _register_both()
    _use("rerank", B, "demo/shared")
    assert "割り当て" in _view()["removals"][B]["reason"]

    def remove():
        plan = _view()["removals"][B]
        return ai.remove_connection(ai.Discovery(revision=plan.get("revision", ""), connection=B, approved=True), REQUEST)

    _refused(409, remove)
    rows = _view()["connections"]
    rows[B]["models"][0]["rerank"] = False
    assert "再ランキング" in _refused(409, _put, rows)
    rows[B]["models"] = []
    _refused(409, _put, rows)
    _use("rerank_reset")
    remove()
    assert B not in _view()["connections"] and A in _view()["connections"]


def test_index_keeps_its_infinity_model_after_the_assignment_is_released(saved, monkeypatch):
    _register_both()
    _use("embed", B, "demo/shared")
    _use("embed_reset")
    index = {"world": "demo", "provider": "infinity", "model": "demo/shared", "url": B, "dim": 3, "status": "一致"}
    monkeypatch.setattr(ai, "_indices", lambda s: [index])
    view = _view()
    assert (B, "demo/shared", "embed", "検索索引") in view["uses"]
    assert "検索索引" in view["removals"][B]["reason"] and "reason" not in view["removals"][A]
    rows = view["connections"]
    rows[B]["models"][0]["embed"] = False
    assert "検索索引" in _refused(409, _put, rows)

    monkeypatch.setattr(ai, "_indices", lambda s: [])
    _put(rows)
    assert not _view()["connections"][B]["models"][0]["embed"]


def test_live_and_standby_search_data_keep_their_infinity_connections(saved, monkeypatch):
    _register_both()

    def slot(name, addr):
        return {"slot": name, "settings": {"provider": "infinity", "url": addr, "model": "demo/shared"}}

    data = {"live": slot("B", B), "standby": slot("A", A)}
    monkeypatch.setattr(ai.store, "list_worlds_db", lambda: [{"world_id": "demo"}])
    monkeypatch.setattr(ai.store, "_read_system_settings_fresh", lambda: copy.deepcopy(saved))
    monkeypatch.setattr(ai.references.state, "read", lambda world: data)
    monkeypatch.setattr(ai.references.state, "locked", lambda world: nullcontext((None, data)))
    view = _view()
    for addr, label in ((B, "公開中の検索データB"), (A, "待機中の検索データA")):
        assert (addr, "demo/shared", "embed", label) in view["uses"]
        assert label in view["removals"][addr]["reason"]
        rows = copy.deepcopy(view["connections"])
        rows[addr]["models"] = []
        assert label in _refused(409, _put, rows)

    data["standby"] = None
    rows = _view()["connections"]
    rows[A]["models"] = []
    _put(rows)
    assert _view()["connections"][A]["models"] == []


def test_infinity_index_is_compared_with_the_model_it_was_built_with(saved, monkeypatch):
    from sherpa import embeddings
    from sherpa.es import reading
    from sherpa.routers import embed_tuning

    _register_both()
    meta = {"embed_provider": "infinity", "embed_model": "demo/shared", "embed_url": B, "dim": 3,
            "embed_algo": embeddings.EMBEDDING_INPUT_ALGORITHM_ID, "quant": embeddings.ES_VECTOR_QUANT}
    monkeypatch.setattr(ai.store, "list_worlds_db", lambda: [{"world_id": "demo"}])

    def row(**changes):
        monkeypatch.setattr(reading, "index_meta_read", lambda world, timeout: ({**meta, **changes}, False))
        return embed_tuning.indices(saved)[0]

    assert row() == {"world": "demo", "model": "demo/shared", "provider": "infinity", "dim": 3, "url": B, "status": "一致"}
    assert "再取り込み" in row(embed_algo="old")["status"]
    assert row(embed_url="http://other.internal:7997")["status"] == "設定を確認してください"
    assert row(embed_url=None)["unavailable"]  # 接続先が不明な索引を未使用として扱わない


def test_assignment_requires_registered_use_approval_and_current_revision(saved):
    _register_both()
    _refused(422, _use, "rerank", A, "demo/shared")
    _refused(422, _use, "rerank", LOCAL, "bge-m3")
    _refused(422, _use, "embed", A, "demo/shared", approved=False)
    _refused(422, _use, "embed_reset", approved=False)
    _refused(422, _use, "embed_reset", A)
    old = _view()["revision"]
    _use("embed", A, "demo/shared")
    _refused(409, _use, "embed_reset", revision=old)
    saved["ollama_allowlist"] = ["gpu.internal:7998"]
    _refused(422, _use, "embed", A, "demo/shared")
    assert _view()["assignments"]["embed"] == [A, "demo/shared"]


@pytest.mark.parametrize("addr, conn", [
    ("http://other.internal:7997", _infinity("許可なし", embed=True)),
    (A + "/v1", _infinity("パス付き", embed=True)),
    ("http://user:pass@gpu.internal:7997", _infinity("資格情報付き", embed=True)),
    ("http://localhost:11434/", _infinity("Ollama と同じ宛先", embed=True)),
    ("http://LOCALHOST:11434", _infinity("Ollama の表記ゆれ", embed=True)),
    ("cloud", _infinity("クラウド", embed=True)),
    (LOCAL, _infinity("種別の変更", embed=True)),
    (A, _infinity("用途なし")),
    (A, _infinity("チャット", embed=True, chat=True)),
    ("http://localhost:11435", {"name": "Ollama", "models": [{"name": "demo", "embed": True, "rerank": True}]}),
])
def test_invalid_registration_is_refused_without_saving(saved, addr, conn):
    before = copy.deepcopy(saved)
    _refused(422, _put, {**_view()["connections"], addr: conn})
    assert saved == before


def test_kind_cannot_be_dropped_and_keys_are_not_accepted(saved):
    _register_both()
    rows = _view()["connections"]
    del rows[A]["kind"]
    _refused(422, _put, rows)
    assert _view()["connections"][A]["kind"] == "infinity"
    with pytest.raises(ValidationError):
        ai.Connection(**_infinity("鍵付き", embed=True), api_key="dummy")


def test_infinity_is_never_selected_for_chat_or_current_search(saved):
    _register_both()
    before = copy.deepcopy(saved)
    for call in (lambda: ai.selection(saved, A, "demo/shared", "embed"),
                 lambda: ai.selection(saved, A, "demo/shared", "chat", temporary=True)):
        assert "対応していません" in _refused(422, call)
    assert saved == before
