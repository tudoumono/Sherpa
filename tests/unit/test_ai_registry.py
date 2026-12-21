"""管理者が登録したモデルと実際の選択。"""
import pytest
from fastapi import HTTPException

from sherpa import ai_targets
from sherpa.routers.extras import ai_registry as ai


def test_same_model_on_other_server_does_not_move_embedding(monkeypatch):
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    settings = {"ollama_url": "http://localhost:11434", "embed_provider": "ollama"}
    other = "http://localhost:11435"
    updates = ai.selection(settings, other, "bge-m3", "chat")
    after = {**settings, **updates}
    assert ai_targets.codex_target({}, after).base == other
    assert ai_targets.embed_target(after).base == settings["ollama_url"]


def test_cannot_drop_active_embedding():
    settings = {"embed_provider": "ollama"}
    registry = ai.registry(settings)
    with pytest.raises(HTTPException) as exc:
        ai.ensure_references(settings, registry, {}, [])
    assert exc.value.status_code == 409


def test_model_can_restrict_but_never_expand_image_permission():
    settings = {"ai_registry": ai.registry({})}
    settings["ai_registry"]["cloud"]["models"][0]["image"] = False
    assert not ai.image_input.codex_image_input(settings, ollama=False)
    settings["ai_registry"]["cloud"]["models"][0]["image"] = True
    settings["codex_image_input"] = {"openai": False}
    assert not ai.image_input.codex_image_input(settings, ollama=False)


def test_ollama_image_permission_follows_actual_destination_for_mcp_and_codex():
    first, other = "http://localhost:11434", "http://localhost:11435"
    settings = {"codex_image_input": {"ollama": True}, "ollama_url": first}
    settings.update(ai.selection(settings, first, "sample", "chat"))
    settings["ai_registry"] = {url: {"models": [{"name": "sample", "chat": True, "image": url == first}]}
                               for url in (first, other)}
    for addr in (first, other):
        assert ai.image_input.codex_image_input(settings, ollama=True, ollama_url=addr) == (addr == first)
        env = ai.image_input.mcp_env(settings, ollama=True, ollama_url=addr)
        assert (env.get(ai.image_input.MCP_ENV) == "0") == (addr == other)


def test_unsaved_check_keeps_draft_out_of_registry_and_respects_image_denial():
    settings = {"ai_registry": ai.registry({})}
    before = ai._revision(settings)
    candidate = ai.Model(name="sample", chat=True)
    ids, pending = ai._check_plan(settings, "cloud", candidate)
    assert ids == ["codex.codex", "codex.sample_tools"]
    assert ai.model_catalog.codex_model("openai", pending) == "sample"
    assert ai._revision(settings) == before
    with pytest.raises(HTTPException):
        ai._check_plan(settings, "cloud", ai.Model(name="sample", chat=True, image=True))


def test_fractional_search_deadline_reaches_search():
    from sherpa.es import search
    req = ai.settings.SystemSettingsReq(search_embed_timeout_s=1.75)
    assert search._search_embed_timeout_s(req.model_dump(exclude_unset=True)) == 1.75


def test_registry_protects_saved_embedding_while_embedding_is_disabled(monkeypatch):
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    settings = {"embed_provider": "ollama", "ollama_url": "http://localhost:11434"}
    before = ai.registry(settings)
    after = ai.registry(settings)
    models = after[settings["ollama_url"]]["models"]
    models.remove(next(m for m in models if m["name"] == "bge-m3"))
    with pytest.raises(HTTPException) as exc:
        ai.ensure_references(settings, before, after, [])
    assert exc.value.status_code == 409


def test_investigation_binding_is_independent_and_never_falls_back():
    from sherpa import chat_methods, ops_assistant

    addr = "http://localhost:11438"
    s = {"ollama_url": "http://localhost:11434", "codex_default_model_provider": "ollama"}
    before = ops_assistant.destination(s)
    registry = ai.registry(s)
    item = {"name": "admin-only", "chat": True, "audience": "admin", "label": "調査"}
    registry[addr] = {"name": "調査用", "models": [item]}
    bound = chat_methods.binding(s, addr, item["name"])
    current = {**s, "ai_registry": registry, "ops_model": bound}
    target = ops_assistant.destination(current)
    assert target["model"] == "admin-only" and target["host"] == "localhost:11438"
    assert target["target"] != before["target"]
    assert ai_targets.codex_target({}, current) == ai_targets.codex_target({}, s)
    assert ai_targets.embed_target(current) == ai_targets.embed_target(s)
    assert chat_methods.options(current, "user") == []
    with pytest.raises(HTTPException):
        ops_assistant.ask(current, before["target"], {})
    with pytest.raises(HTTPException):
        ops_assistant.destination({**current, "ops_model": {**bound, "destination": "changed"}})
    after = {**registry, addr: {"name": "調査用", "models": [{**item, "audience": ""}]}}
    with pytest.raises(HTTPException):
        ai.ensure_references(current, registry, after, [])
    with pytest.raises(HTTPException):
        ops_assistant.destination({**current, "ai_registry": after})


def test_cloud_model_does_not_create_a_local_registration(monkeypatch):
    from sherpa.routers.extras import method_assignments

    monkeypatch.setattr(ai.store, "list_audit", lambda **kw: [])
    local = "http://localhost:11434"
    model = "gpt-5.4"
    settings = {"ollama_url": local, "codex_default_model_provider": "openai",
                "model_catalog": {"codex": {"codex": {"allowed": [model], "default": model}}}}
    registry = ai.registry(settings)
    assert any(m["name"] == model for m in registry["cloud"]["models"])
    assert not any(m["name"] == model for m in registry[local]["models"])
    assert method_assignments.summary(settings, registry)["chat_default"] == ("cloud", model)
    settings["codex_default_model_provider"] = "ollama"
    assert method_assignments.summary(settings, registry)["chat_default_legacy"]
    settings["model_catalog"]["ollama"] = {"codex": {"allowed": ["local-chat"], "default": "local-chat"}}
    registry = ai.registry(settings)
    assert [m["name"] for m in registry[local]["models"] if m["chat"]] == ["local-chat"]
    summary = method_assignments.summary(settings, registry)
    assert not summary["chat_default_legacy"] and summary["chat_default"] == (local, "local-chat")
    assert not any(r[0] == local and r[1] == model for r in ai._uses(settings, []))


@pytest.mark.parametrize("keep_embed", [False, True])
def test_remove_inherited_ollama_chat_without_changing_cloud_or_embedding(keep_embed):
    local, name = "http://localhost:11434", "cloud-demo"
    settings = {"ollama_url": local, "codex_default_model_provider": "ollama", "embed_provider": "ollama",
                "model_catalog": {"codex": {"codex": {"allowed": [name], "default": name}}}}
    before = ai.registry(settings)
    before[local]["models"].append(ai.Model(name=name, chat=True, embed=keep_embed).model_dump())
    settings["ai_registry"] = before
    assert ai._legacy_ollama(settings) == (local, name)
    assert not ai._stop_inheritance(settings, before, before)
    after = ai.registry(settings)
    if keep_embed:
        after[local]["models"][-1]["chat"] = False
    else:
        after[local]["models"].pop()
    ai.ensure_references(settings, before, after, [])
    updated = {**settings, "ai_registry": after, **ai._stop_inheritance(settings, before, after)}
    assert not ai.model_catalog.codex_model("ollama", updated)
    assert not ai.ops_approval.summary(updated)[1]["available"]
    assert ai.model_catalog.codex_model("openai", updated) == name
    assert ai.registry(updated)["cloud"] == before["cloud"]
    assert ai_targets.embed_target(updated) == ai_targets.embed_target(settings)
    explicit = {**updated, **ai.selection(updated, local, name, "chat")}
    assert ai.model_catalog.codex_model("ollama", explicit) == name
    with pytest.raises(HTTPException, match="標準モデル"):
        ai.ensure_references(explicit, before, after, [])
    if not keep_embed:
        with pytest.raises(HTTPException, match="検索索引"):
            ai.ensure_references(settings, before, after, [{"provider": "ollama", "model": name}])
