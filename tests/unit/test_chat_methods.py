"""質問ごとの調べ方の公開範囲と送信先。"""
import pytest
from fastapi import HTTPException

from sherpa import ai_targets, chat_methods, chat_run
from sherpa.routers.extras import ai_registry

LOCAL = "http://localhost:11435"


def _settings():
    return {"ollama_url": "http://localhost:11434", "embed_provider": "ollama",
            "ai_registry": {LOCAL: {"name": "内部名", "models": [
                {"name": "sample", "chat": True, "audience": "all", "label": "標準", "description": "文書を調べる"},
                {"name": "hidden", "chat": True, "audience": "admin", "label": "検証用"},
                {"name": "legacy", "chat": True}]}}}


def test_public_methods_hide_old_and_private_models_and_refuse_forged_choice():
    system = _settings()
    choices = chat_methods.options(system, "user")
    assert [m["label"] for m in choices] == ["標準"]
    assert LOCAL not in str(choices) and "内部名" not in str(choices)
    hidden = chat_methods.options(system, "admin")[1]
    with pytest.raises(HTTPException):
        chat_methods.resolve(system, {}, "user", hidden["id"], False)


def test_selected_route_survives_queue_without_changing_embedding_and_rejects_changed_address(monkeypatch):
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    system = _settings()
    token = chat_methods.options(system, "user")[0]["id"]
    user, pending = chat_methods.resolve(system, {"codex_model_provider": "openai"}, "user", token, False)
    queued = chat_run.turn_request("例", "test", "user", [], True, settings=user, sys_settings=pending)
    target = ai_targets.codex_target(queued["settings"], queued["sys_settings"])
    assert (target.base, target.model) == (LOCAL, "sample")
    assert ai_targets.embed_target(pending).base == system["ollama_url"]
    system["ai_registry"]["http://localhost:11436"] = system["ai_registry"].pop(LOCAL)
    with pytest.raises(HTTPException):
        chat_methods.resolve(system, {}, "user", token, False)


def test_admin_only_cannot_become_chat_default():
    with pytest.raises(HTTPException):
        ai_registry.selection(_settings(), LOCAL, "hidden", "chat")


def test_provider_cannot_resume_selected_method_at_another_ollama_host():
    from sherpa import chat_history, chat_service
    from sherpa.providers.codex.provider import CodexProvider

    system = _settings()
    token = chat_methods.options(system, "user")[0]["id"]
    user, pending = chat_methods.resolve(system, {"agent": "codex"}, "user", token, False)

    def plan(url):
        provider = CodexProvider(model="sample", ollama_base_url=url, system_settings=pending)
        return chat_service._plan_send("u", user, pending, provider, web_search=False,
                                       tools_availability={}, personal_only=False)

    current = plan(LOCAL)
    assert not current["held"]
    assert current["settings"]["method"] == {"label": "標準", "model": "sample", "provider": "ollama"}
    keep = chat_history._same_target(current["target"])
    assert keep({"sent_to": current["target"]}, {})
    assert not keep({"sent_to": "ollama"}, {})
    assert plan("http://localhost:11436")["held"]


def test_external_send_local_decision_does_not_silently_substitute_selected_method():
    system = {"ai_registry": {"cloud": _settings()["ai_registry"][LOCAL]},
              "external_send_review": {"state": "local", "routes": ["personal_only"]}}
    token = chat_methods.options(system, "user")[0]["id"]
    with pytest.raises(HTTPException) as error:
        chat_methods.resolve(system, {"agent": "codex"}, "user", token, True)
    assert error.value.status_code == 403
    assert "社内AI" in error.value.detail


def test_return_to_default_never_attaches_a_published_method(monkeypatch):
    from sherpa import chat_history, store
    rows = [{"role":"user", "content":"限定", "sent_to":"method:abc"}, {"role":"assistant", "content":"内容"}]
    monkeypatch.setattr(store, "recent_messages", lambda *a,**kw: rows)
    assert not chat_history._history_pairs(1, target="ollama")
    assert not chat_history._history_pairs(1, target="method:other")
    assert chat_history._history_pairs(1, target="method:abc")


def test_private_default_cannot_use_an_alias():
    assert chat_methods.endpoint_id("http://localhost") == chat_methods.endpoint_id("http://LOCALHOST.:80/")
    assert chat_methods.endpoint_id("http://localhost:443") != chat_methods.endpoint_id("https://localhost")
    system = _settings()
    system.update({"model_catalog":{"ollama":{"codex":{"default":"hidden"}}}})
    with pytest.raises(HTTPException) as exc:
        chat_methods.check_default(system, {"codex_model_provider":"ollama", "ollama_url":LOCAL+"/"}, False)
    assert exc.value.status_code == 403


def test_queued_default_rechecks_registration_and_role(monkeypatch):
    from sherpa import store
    registry = _settings()["ai_registry"]
    settings = {"agent": "codex", "ollama_url": LOCAL, "codex_model_provider": "ollama"}
    system = {"model_catalog": {"ollama": {"codex": {"default": "hidden"}}}}
    queued = chat_run.turn_request("確認", "test", "user", [], True, settings=settings, sys_settings=system)
    monkeypatch.setattr(store, "get_user", lambda uid: {"role": "user", "status": "active"})
    monkeypatch.setattr(store, "get_key_settings", lambda uid, fields: (
        {}, {"ai_registry": registry} if "ai_registry" in fields else {}))
    monkeypatch.setattr(chat_run, "_turn_run_fn", lambda *args, **kwargs: pytest.fail("管理者専用が実行された"))
    with pytest.raises(HTTPException) as exc:
        chat_run.run_fn_factory_from_request(queued)(1)
    assert exc.value.status_code == 403


def test_unsupported_cloud_cannot_be_selected_as_default(monkeypatch):
    from sherpa.routers.extras import method_assignments
    monkeypatch.setattr(chat_methods.keys, "openai_key_target", lambda _: "old")
    monkeypatch.setattr(chat_methods.llm, "openai_endpoint_kind", lambda _: "custom")
    profiles = {"cloud": {"name": "Cloud", "models": [
        {"name": "example", "chat": True, "audience": "all", "label": "標準"}]}}
    req = ai_registry.Registry(connections=profiles, approved=True, revision="v", chat_default=("cloud", "example"))
    with pytest.raises(HTTPException):
        method_assignments.assignment({}, profiles, req)


def test_default_bound_to_confirmed_destination_and_never_falls_back():
    system = _settings()
    system[chat_methods.DEFAULT_KEY] = chat_methods.binding(system, LOCAL, "sample")
    assert chat_methods.default_token(system, {})
    system["ai_registry"].pop(LOCAL)
    with pytest.raises(HTTPException):
        chat_methods.default_token(system, {})


def test_method_snapshot_survives_relabel_and_preserves_personal_overrides():
    from sherpa.providers.codex.provider import CodexProvider

    system = _settings()
    system.update(web_search_allowed=True, chat_method_default=chat_methods.binding(system, LOCAL, "sample"))
    choice, = chat_methods.options(system, "user")
    assert choice["default"] and not choice["web_search"]
    assert not chat_methods.options(system, "user", {"codex_model_provider": "openai"})[0]["default"]
    user, pending = chat_methods.resolve(system, {}, "user", choice["id"], False)
    actual = CodexProvider(model="sample", ollama_base_url=LOCAL, system_settings=pending)
    answer = chat_methods.snapshot(actual, user, pending)
    system["ai_registry"][LOCAL]["models"][0]["label"] = "変更後"
    assert answer == {"label": "標準", "model": "sample", "provider": "ollama"}
    with pytest.raises(HTTPException):
        chat_methods.resolve(system, {}, "user", choice["id"], False)
    assert chat_methods.can_search_web(system, "openai")
    assert not chat_methods.can_search_web(system, "azure")


def test_method_metadata_is_saved_with_its_question(monkeypatch):
    from sherpa import chat_service
    from sherpa.providers.codex.provider import CodexProvider
    from tests.unit.test_chat_service import _answer_message, _fixed_result, _mock_store_no_db, _turn

    _mock_store_no_db(monkeypatch)
    saved = []
    monkeypatch.setattr(chat_service.store_investigation, "save_investigation_record",
                        lambda mid, cid, **kw: saved.append((mid, cid)))
    system = _settings()
    token = chat_methods.options(system, "user")[0]["id"]
    selected, pending = chat_methods.resolve(system, {"agent": "codex"}, "user", token, False)
    provider = CodexProvider(model="sample", ollama_base_url=LOCAL, system_settings=pending)
    monkeypatch.setattr(provider, "run", lambda _: iter([_fixed_result("答え")]))
    msg = _answer_message(_turn(provider=provider, settings=selected, sys_settings=pending, lens="investigate"))
    assert msg["answer"]["method"] == {"label": "標準", "provider": "ollama", "model": "sample"}
    assert msg["answer"]["user_message_id"] != msg["id"]
    assert saved == [(msg["id"], 999)]


def test_personal_ollama_does_not_follow_cloud_or_unconfirmed_methods(monkeypatch):
    from sherpa import external_send_review

    user = {"agent": "codex", "ollama_url": LOCAL}
    system = {**_settings(), "codex_default_model_provider": "openai"}
    for kind in ("openai", "azure"):
        system["openai_endpoint_kind"] = kind
        assert external_send_review.review_turn(user, system, personal_only=False)[1] == external_send_review.HOLD
    system["ai_registry"]["cloud"] = system["ai_registry"][LOCAL]
    system["openai_endpoint_kind"] = "openai"
    monkeypatch.setattr(chat_methods.keys, "openai_key_target", lambda _: "registered")
    monkeypatch.setattr(chat_methods.llm, "openai_endpoint_kind", lambda _: "openai")
    token = next(item["id"] for addr, item in chat_methods._published(system, "user") if addr == "cloud")
    with pytest.raises(HTTPException, match="管理者"):
        chat_methods.resolve(system, user, "user", token, False)
    user["codex_model_provider"] = "ollama"
    assert external_send_review.review_turn(user, system, personal_only=False)[1] == external_send_review.PASS
    user["ollama_url"] = "https://example.com"
    assert external_send_review.review_turn(user, system, personal_only=False)[1] == external_send_review.HOLD
