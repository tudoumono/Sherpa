"""登録画面には埋め込み先のホストとポートだけを表示する。"""
from sherpa.publication import models


def test_destination_hides_credentials_and_path():
    saved = {"model": "example", "provider": "infinity",
             "url": "https://user:pass@search.example:8111/path?q=value"}
    assert models.display_endpoint(saved) is None
    saved["target"] = models._target({}, saved["url"])
    assert models.display_endpoint(saved) == "search.example:8111"
    assert models.display_endpoint({}) is None


def test_cloud_destination_requires_matching_target(monkeypatch):
    system = {"openai_endpoint_kind": "openai"}
    monkeypatch.setattr(models.store, "get_system_settings", lambda: system)
    saved = {"model": "example", "provider": "openai", "target": models._target(system, None)}
    assert models.display_endpoint(saved) == "api.openai.com:443"
    assert models.display_endpoint(dict(saved, target="other")) is None


def test_first_registration_uses_infinity_assignment_without_exposing_settings(monkeypatch):
    from sherpa.routers.world_admin import listing

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(listing.base, "_current_user", lambda req: {"role": "admin", "uid": "admin"})
    monkeypatch.setattr(listing.store, "list_worlds_db", lambda: [])
    config = {"ai_assignments": {"embed": {"connection": "http://search.example:8111", "model": "sample"}}}
    monkeypatch.setattr(listing.store, "_read_system_settings_fresh", lambda: config)
    assert listing.worlds_list(None) == {
        "worlds": [], "registration_embedding": {"endpoint": "search.example:8111", "model": "sample"}
    }


def test_unpublished_folder_does_not_claim_next_assignment(monkeypatch):
    from sherpa.es import indices
    from sherpa.publication import overview

    monkeypatch.setattr(overview.state, "read", lambda world: None)
    monkeypatch.setattr(models.store, "_read_system_settings_fresh", lambda: {"ollama_embed_url": "http://local.example:11434", "embed_provider": "ollama"})
    monkeypatch.setattr(models.store, "get_world", lambda world: {"last_sig": "saved"})
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    meta = {"embed_provider": "ollama", "embed_model": "saved", "embed_url": "http://local.example:11434"}
    monkeypatch.setattr(indices, "_index_meta_read", lambda world, timeout: (meta, False))
    result = overview.summary("sample")
    assert result["live"] is None
    assert result["embedding"]["endpoint"] == "local.example:11434"
    monkeypatch.setattr(indices, "_index_meta_read", lambda world, timeout: (None, True))
    assert overview.summary("sample")["embedding"] is None
