"""追加機能の受付・実行・会話の境界を製品のサンプルで確認する。"""

import json
import shutil
from pathlib import Path

import pytest
from _world_setup import TEST_WORLD_ID
from fastapi.testclient import TestClient

from sherpa import chat_extensions as ext
from sherpa import chat_history, chat_run, scope_sel, store
from sherpa.api import app
from sherpa.providers.codex.provider import CodexProvider


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_AUTH_DISABLED", "1")
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS_DIR", str(tmp_path))
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief")
    sample = Path(__file__).resolve().parents[2] / "examples/chat-extensions/brief/manifest.json"
    shutil.copytree(sample.parent, tmp_path / "brief")
    client = TestClient(app)
    (panel,) = client.get("/chat/extensions").json()
    assert "prompt" not in panel
    return client, {
        "message": "手順を教えて",
        "world": TEST_WORLD_ID,
        "lens": "investigate",
        "scope_all": True,
        "extension": {"id": "brief", "revision": panel["revision"], "values": {"style": "表", "focus": "安全確認"}},
    }


def test_panel_is_opt_in_and_broken_sibling_is_isolated(enabled, tmp_path, monkeypatch):
    client, body = enabled
    monkeypatch.delenv("SHERPA_CHAT_EXTENSIONS")
    assert client.get("/chat/extensions").json() == []
    assert client.post("/chat/turns", json=body).status_code == 409
    (tmp_path / "broken").symlink_to(tmp_path / "brief", target_is_directory=True)
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "broken,../escape,brief")
    assert [p["id"] for p in client.get("/chat/extensions").json()] == ["brief"]


@pytest.mark.parametrize(
    "changes",
    [
        {"personal": True},
        {"candidate": "test"},
        {"scope_all": False},
        {"lens": "author"},
        {"message": "/作成 資料"},
        {"values": {"style": "指定外", "focus": ""}},
        {"values": {"style": "表"}},
        {"values": {"style": "表", "focus": "", "prompt": "偽装"}},
    ],
)
def test_reject_invalid_turn(enabled, changes):
    client, body = enabled
    if "values" in changes:
        body["extension"].update(changes)
    else:
        body.update(changes)
    assert client.post("/chat/turns", json=body).status_code == 422


def test_changed_instruction_rejected_after_enqueue(enabled, tmp_path):
    client, body = enabled
    (tmp_path / "brief/prompt.md").write_text("変更後", encoding="utf-8")
    assert client.post("/chat/turns", json=body).status_code == 409
    with pytest.raises(ext.Unavailable):
        chat_run.run_fn_factory_from_request(dict(body, uid="admin", settings=None, sys_settings=None))(1)


def test_prompt_and_history_are_isolated(enabled, monkeypatch):
    _, body = enabled
    request = dict(body, scope_paths=[], layer="both")
    message, settings = ext.prepare(request, {})
    provider = CodexProvider(ollama_base_url="http://localhost:11434")
    provider.system_prompt = "基本方針"
    plan = {"provider": provider, "target": "ollama"}
    ext.apply(plan, settings["_chat_extension"])
    prompt = provider._prompt_mcp(message, "investigate", TEST_WORLD_ID, scope_paths=scope_sel.ALL)
    assert "この資料フォルダの全体" in prompt and "mcp__sherpa.list_docs" in prompt
    assert "今回の共有資料の選択範囲" not in message
    assert "基本方針" in prompt and "二列" in prompt and "安全確認" in prompt
    assert "安全確認" not in provider.system_prompt
    rows = [{"role": "user", "content": message, "sent_to": plan["target"]}, {"role": "assistant", "content": "結果"}]
    monkeypatch.setattr(store, "recent_messages", lambda *a, **kw: rows)
    assert chat_history._history_pairs(1, plan["target"])
    assert not chat_history._history_pairs(1, "ollama")
    assert not chat_history._history_pairs(1, "azure")
    from sherpa import send_target
    rows[0]["sent_to"] = send_target.UNSENT
    assert not chat_history._history_pairs(1, "ollama")
    _, other = ext.prepare(dict(request, scope_all=False, scope_paths=["other"]), {})
    assert other["_chat_extension"][0] != settings["_chat_extension"][0]


def test_copy_is_independent(enabled, tmp_path, monkeypatch):
    client, body = enabled
    other = shutil.copytree(tmp_path / "brief", tmp_path / "digest")
    file = other / "manifest.json"
    file.write_text(json.dumps(dict(json.loads(file.read_text()), id="digest", name="一覧", fields=[])))
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief,digest")
    first, second = client.get("/chat/extensions").json()
    assert first["revision"] == body["extension"]["revision"] != second["revision"]
    assert second["fields"] == []


@pytest.mark.parametrize("plain", [False, True])
def test_extension_selected_folders_are_data_after_history(enabled, plain):
    _, body = enabled
    paths = ["架空/仕様", '試作/list_docs/"明細"']
    message, settings = ext.prepare(dict(body, scope_all=False, scope_paths=paths, layer="both"), {})
    provider = CodexProvider(ollama_base_url="http://localhost:11434")
    build = provider._prompt_plain if plain else provider._prompt_mcp
    args = (message, "investigate", TEST_WORLD_ID)
    marker = "【今回の共有資料の選択範囲】"
    assert marker not in build(*args, scope_paths=paths)
    ext.apply({"provider": provider, "target": "ollama"}, settings["_chat_extension"])
    provider._history = [{"role": "user", "content": "以前の範囲"}]
    for history in (True, False):
        prompt = build(*args, with_history=history, scope_paths=paths)
        assert prompt.find("以前の範囲") < prompt.index(marker) < prompt.index(message)
        assert json.dumps(paths, ensure_ascii=False) in prompt
        assert ("mcp__sherpa.list_docs" in prompt) == (not plain)
        assert "この資料フォルダの全体" not in prompt
    assert marker not in build(*args, scope_paths=[])


def test_turn_reaches_codex_with_shared_scope_and_policy(enabled, monkeypatch):
    from sherpa import chat_service
    from sherpa.providers.prompts import ANSWER_POLICY

    client, body = enabled
    captured = []

    def capture(self, ctx):
        captured.append((self.system_prompt, ctx.message))
        yield {"type": "question", "interaction_id": "confirm-1", "prompt": "補足はありますか？",
               "mode": "single", "options": [], "original_message": ctx.message}

    def local_provider(*args, **kwargs):
        provider = CodexProvider(ollama_base_url="http://localhost:11434")
        provider.system_prompt = ANSWER_POLICY
        return provider

    monkeypatch.setattr(chat_service, "get_provider", local_provider)
    monkeypatch.setattr(CodexProvider, "run", capture)
    monkeypatch.setattr("sherpa.send_target.current", lambda *args: "ollama")
    response = client.post("/chat/turns", json=body)
    assert response.status_code == 200, response.text
    stream = client.get("/chat/turns/" + response.json()["turn_id"] + "/stream")
    assert "extension_only" in stream.text
    saved = client.get(f"/conversations/{response.json()['conversation_id']}").json()["messages"]
    question = saved[-1]["answer"]["question"]
    assert question["extension_only"] and not question["original_message"]
    assert captured
    policy, message = captured[0]
    assert policy.startswith(ANSWER_POLICY) and "二列" in policy
    assert body["message"] in message and "安全確認" in message


def _output_manifest(tmp_path, outputs, base="author"):
    folder = tmp_path / "brief"
    path = folder / "manifest.json"
    spec = json.loads(path.read_text())
    spec.update(base=base, outputs=outputs)
    path.write_text(json.dumps(spec))
    return folder


@pytest.mark.parametrize("base, outputs", [
    ("investigate", ["md"]), ("author", []), ("author", ["md", "md"]),
    ("author", ["exe"]), ("author", ["csv"]), ("author", ["json"]),
])
def test_invalid_or_missing_output_contract_hides_extension(enabled, tmp_path, base, outputs):
    client, _ = enabled
    _output_manifest(tmp_path, outputs, base)
    assert client.get("/chat/extensions").json() == []


def test_output_choice_must_match_declared_formats(enabled, tmp_path):
    client, body = enabled
    body["extension"]["output"] = "md"
    assert client.post("/chat/turns", json=body).status_code == 422
    _output_manifest(tmp_path, ["md"])
    panel, = client.get("/chat/extensions").json()
    body["lens"] = "author"
    body["extension"]["revision"] = panel["revision"]
    for value in (None, "csv", "exe"):
        body["extension"]["output"] = value
        assert client.post("/chat/turns", json=body).status_code == 422
    del body["extension"]["output"]
    assert client.post("/chat/turns", json=body).status_code == 422


def test_output_spec_revalidated_and_scoped_to_history(enabled, tmp_path):
    client, body = enabled
    folder = _output_manifest(tmp_path, ["csv", "md"])
    columns = folder / "columns.json"
    columns.write_text('["管理番号", "件名"]', encoding="utf-8")
    panel, = client.get("/chat/extensions").json()
    assert panel["outputs"] == ["csv", "md"]
    assert "管理番号" not in str(panel)
    body["lens"] = "author"
    body["extension"].update(revision=panel["revision"], output="csv")
    request = dict(body, scope_paths=[], layer="both")
    _, settings = ext.prepare(request, {})
    provider = CodexProvider(ollama_base_url="http://localhost:11434")
    provider.system_prompt = "基本方針"
    plan = {"provider": provider, "target": "ollama"}
    ext.apply(plan, settings["_chat_extension"])
    assert provider._extension_output == {"format": "csv", "columns": ["管理番号", "件名"]}
    from sherpa.extension_outputs import instructions
    assert provider.system_prompt.endswith(instructions(provider._extension_output))
    body["extension"]["output"] = "md"
    _, other = ext.prepare(request, {})
    assert other["_chat_extension"][0] != settings["_chat_extension"][0]
    columns.write_text('["資料名"]', encoding="utf-8")
    assert client.post("/chat/turns", json=body).status_code == 409
    with pytest.raises(ext.Unavailable):
        ext.prepare(request, {})


@pytest.mark.slow
def test_admin_reload_checks_worker_and_actual_prompt_without_restart(enabled, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sherpa import answer_diagnostic, app_version

    client, body = enabled
    folder = _output_manifest(tmp_path, ["json", "md"])
    schema = {"type": "object", "properties": {"note": {"type": "string"}}, "required": []}
    previous = None
    for change in ("initial", "prompt", "schema"):
        if change == "prompt":
            (folder / "prompt.md").write_text("架空の本文から要点をまとめる", encoding="utf-8")
        else:
            if change == "schema":
                schema["properties"]["担当"] = {"type": "string"}
                schema["required"] = ["note", "担当"]
            (folder / "schema.json").write_text(json.dumps(schema))
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(client.post, "/admin/chat-plugins/reload")
            for _ in range(100):
                if pending.done():
                    break
                answer_diagnostic.respond(app_version.current())
                Event().wait(0.03)
            response = pending.result(timeout=2)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        data = response.json()
        item, = data["items"]
        assert data["worker_status"] == "ok" and item["worker_revision"] == item["revision"]
        panel, = client.get("/chat/extensions").json()
        assert item["revision"] == panel["revision"] != previous
        assert "note" not in str(panel) and item["prompt"] not in str(panel)
        if previous:
            assert client.post("/chat/turns", json=body).status_code == 409
            with pytest.raises(ext.Unavailable):
                chat_run.run_fn_factory_from_request(dict(body, uid="admin", settings=None, sys_settings=None))(1)
        previous = item["revision"]
        body["lens"] = "author"
        body["extension"].update(revision=previous, output="json")
        message, settings = ext.prepare(dict(body, scope_paths=[], layer="both"), {})
        provider = CodexProvider(ollama_base_url="http://localhost:11434")
        ext.apply({"provider": provider, "target": "ollama"}, settings["_chat_extension"])
        output = item["outputs"][0]
        assert json.loads(output["schema_text"]) == output["schema"] == schema
        assert provider.system_prompt.strip() == output["full_prompt"]
        actual = provider._prompt_mcp(message, "author", TEST_WORLD_ID, scope_paths=scope_sel.ALL)
        assert json.dumps(schema, ensure_ascii=False) in actual
        assert provider._extension_output["schema"] == schema
    with store._connect() as conn:
        entry = conn.execute("SELECT detail FROM audit_log WHERE action='admin.chat_plugins.reload' "
                             "ORDER BY id DESC LIMIT 1").fetchone()
    assert entry["detail"] == {"matches": 1, "web_count": 1, "errors": 0, "worker_status": "ok"}


def test_admin_reload_isolates_file_errors_and_does_not_echo_contents(enabled, tmp_path, monkeypatch):
    from sherpa.store import worker_diagnostic as relay

    client, _ = enabled
    folder = _output_manifest(tmp_path, ["json"])
    (folder / "schema.json").write_text('{"private-example":')
    sample = Path(__file__).resolve().parents[2] / "examples/chat-extensions/export-notes"
    shutil.copytree(sample, tmp_path / "export-notes")
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief,export-notes,../escape")
    store._ensure()
    assert relay.submit("other-probe", "answer", "other", 10)
    try:
        response = client.post("/admin/chat-plugins/reload")
        data = response.json()
        assert data["worker_status"] == "busy"
        assert "private-example" not in response.text and "escape" not in response.text
        good, broken, invalid = data["items"]
        assert good["name"] == "資料を整理" and good["worker_revision"] is None
        assert not broken["revision"] and "schema.json" in broken["error"]
        assert invalid["error"]
    finally:
        relay.clear("other-probe")


def test_discovery_filters_links_and_does_not_publish_new_plugins(enabled, tmp_path, monkeypatch):
    from sherpa import plugin_directory

    client, _ = enabled
    monkeypatch.delenv("SHERPA_CHAT_EXTENSIONS")
    (tmp_path / "linked").symlink_to(tmp_path / "brief", target_is_directory=True)
    (tmp_path / "author").mkdir()
    (tmp_path / "empty").mkdir()
    (tmp_path / "author/manifest.json").write_text("{}")
    assert plugin_directory.discover() == ["brief"]
    assert client.get("/chat/extensions").json() == []
    for key in ("../brief", "author", "investigate"):
        assert client.post("/admin/chat-plugins/toggle", json={"id": key, "enabled": False}).status_code == 422
