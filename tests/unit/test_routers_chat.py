"""`sherpa.routers.chat` の薄い単体テスト（DB/Neo4j 不要・依存を monkeypatch で差し替える）。

RV1 #10: `/chat/turns` は `chat_turns.start_turn` が枠を予約した直後に会話を作る
（`_make_conversation`）ため、`stream_message` 内の `_resolve_lens` が既にスラッシュ接頭辞を除去した本文でタイトルを作るのと異なり、
会話タイトル生成だけ raw な `req.message` を使っていた（`/影響 ...` がそのままタイトルに残る）。
"""
from __future__ import annotations

from sherpa.routers import chat as RC


def test_chat_turns_start_uses_slash_stripped_message_for_conversation_title(monkeypatch):
    captured: dict = {}

    monkeypatch.setattr(RC, "_current_user", lambda request: {"uid": "u1", "role": "user"})
    monkeypatch.setattr(RC, "_check_chat_write", lambda u, cid: None)
    monkeypatch.setattr(RC, "_resolve_world", lambda w: "w1")
    # `chat_turns_start` は Provider 準備を `_prepare_agentic_snapshot` から受け取る——ここでは Provider 系をすべて未使用（DB 不要）にする。
    monkeypatch.setattr(RC, "_prepare_agentic_snapshot", lambda uid, web_search, personal_only, tools=None: (None, None, None, None))
    monkeypatch.setattr(RC, "validated_scope", lambda w, sp, sa=False: RC.scope_sel.ALL)

    def fake_ensure_conversation(conversation_id, message, world, user_id):
        captured["message"] = message
        return 999

    monkeypatch.setattr(RC, "_ensure_conversation", fake_ensure_conversation)

    class _FakeRec:
        turn_id = "turn-x"
        conversation_id = 999

    def fake_start_turn(uid, conversation_factory, request, known_conversation_id=None, scope_paths=None, scope_all=False):
        # 本番と同じ呼び出し順（枠予約の直後・lock の外で会話を作る）。
        conversation_factory()
        return _FakeRec()

    monkeypatch.setattr(RC.chat_turns, "start_turn", fake_start_turn)

    req = RC.ChatReq(message="/影響 消費税率を変えたい", world="w1", scope_all=True)
    out = RC.chat_turns_start(req, request=None)

    assert captured["message"] == "消費税率を変えたい"   # スラッシュ接頭辞が除かれている
    assert out == {"turn_id": "turn-x", "conversation_id": 999}


def test_chat_turns_start_no_slash_message_unchanged(monkeypatch):
    """スラッシュ接頭辞が無ければそのまま（誤って本文を壊さない）。"""
    captured: dict = {}

    monkeypatch.setattr(RC, "_current_user", lambda request: {"uid": "u1", "role": "user"})
    monkeypatch.setattr(RC, "_check_chat_write", lambda u, cid: None)
    monkeypatch.setattr(RC, "_resolve_world", lambda w: "w1")
    # `chat_turns_start` は Provider 準備を `_prepare_agentic_snapshot` から受け取る——ここでは Provider 系をすべて未使用（DB 不要）にする。
    monkeypatch.setattr(RC, "_prepare_agentic_snapshot", lambda uid, web_search, personal_only, tools=None: (None, None, None, None))
    monkeypatch.setattr(RC, "validated_scope", lambda w, sp, sa=False: RC.scope_sel.ALL)

    def fake_ensure_conversation(conversation_id, message, world, user_id):
        captured["message"] = message
        return 999

    monkeypatch.setattr(RC, "_ensure_conversation", fake_ensure_conversation)

    class _FakeRec:
        turn_id = "turn-x"
        conversation_id = 999

    def fake_start_turn(uid, conversation_factory, request, known_conversation_id=None, scope_paths=None, scope_all=False):
        conversation_factory()
        return _FakeRec()

    monkeypatch.setattr(RC.chat_turns, "start_turn", fake_start_turn)

    req = RC.ChatReq(message="消費税率を変えたい", world="w1", scope_all=True)
    RC.chat_turns_start(req, request=None)

    assert captured["message"] == "消費税率を変えたい"


def test_chat_turns_start_personal_only_does_not_resolve_world(monkeypatch):
    """範囲が無く個人ワークスペースだけのターンは、資料フォルダが解決できなくても 404 にしない。"""
    called: list = []
    monkeypatch.setattr(RC, "_current_user", lambda request: {"uid": "u1", "role": "user"})
    monkeypatch.setattr(RC, "_check_chat_write", lambda u, cid: None)
    monkeypatch.setattr(RC, "_resolve_world", lambda w: "gone")
    monkeypatch.setattr(RC, "validated_scope", lambda *a, **k: called.append(a) or (_ for _ in ()).throw(AssertionError("呼ばない")))
    monkeypatch.setattr(RC, "_codex_sandbox_enabled", lambda: True)
    monkeypatch.setattr(RC, "_prepare_agentic_snapshot", lambda uid, web_search, personal_only, tools=None: (None, None, None, None))
    monkeypatch.setattr(RC, "_ensure_conversation", lambda *a: 999)

    class _FakeRec:
        turn_id = "turn-x"
        conversation_id = 999

    monkeypatch.setattr(RC.chat_turns, "start_turn",
                        lambda uid, conversation_factory, request, known_conversation_id=None, scope_paths=None, scope_all=False: _FakeRec())
    out = RC.chat_turns_start(RC.ChatReq(message="個人のメモを読んで", world="gone", personal=True), request=None)
    assert out == {"turn_id": "turn-x", "conversation_id": 999} and not called


def test_chat_turns_start_passes_scope_all_to_start_turn(monkeypatch):
    """全体と未選択は実行中の一覧で区別できるよう、start_turn へ scope_all も渡す。"""
    got: list = []
    monkeypatch.setattr(RC, "_current_user", lambda request: {"uid": "u1", "role": "user"})
    monkeypatch.setattr(RC, "_check_chat_write", lambda u, cid: None)
    monkeypatch.setattr(RC, "_resolve_world", lambda w: "w1")
    monkeypatch.setattr(RC, "validated_scope", lambda w, sp, sa=False: RC.scope_sel.ALL)
    monkeypatch.setattr(RC, "_prepare_agentic_snapshot", lambda uid, web_search, personal_only, tools=None: (None, None, None, None))
    monkeypatch.setattr(RC, "_validate_tools_availability", lambda *a, **k: None)

    class _FakeRec:
        turn_id = "t"
        conversation_id = 1

    def fake_start_turn(**kw):
        got.append(kw)
        return _FakeRec()

    monkeypatch.setattr(RC.chat_turns, "start_turn", fake_start_turn)
    RC.chat_turns_start(RC.ChatReq(message="x", world="w1", scope_all=True), request=None)
    assert got[0]["scope_all"] is True and got[0]["scope_paths"] == []


def test_chat_turns_running_returns_scope_all(monkeypatch):
    from datetime import datetime, timezone
    from sherpa.chat_turns import Turn
    monkeypatch.setattr(RC, "_current_user", lambda request: {"uid": "u1", "role": "user"})
    t = Turn(turn_id="t", uid="u1", conversation_id=1, started_at=datetime.now(timezone.utc),
             scope_paths=[], done=False, scope_all=True)
    monkeypatch.setattr(RC.chat_turns, "list_running", lambda uid, all_users=False: [t])
    out = RC.chat_turns_running(request=None, all=False)
    assert out["turns"][0]["scope_all"] is True and out["turns"][0]["scope_paths"] == []


def test_turn_row_reads_scope_all_and_the_old_list_shape():
    from datetime import datetime, timezone
    from sherpa import chat_turns
    base = {"turn_id": "t", "user_id": "u", "conversation_id": 1, "started_at": datetime.now(timezone.utc), "status": "queued"}
    t = chat_turns._turn({**base, "scope_paths": {"scope_paths": [], "scope_all": True}})
    assert t.scope_all is True and t.scope_paths == []
    old = chat_turns._turn({**base, "scope_paths": ["a"]})
    assert old.scope_all is False and old.scope_paths == ["a"]


class _FakeAgenticProvider:
    def _agentic_target_check(self) -> None:
        return None


def test_prepare_agentic_snapshot_reads_settings_exactly_once_and_builds_the_provider_from_it(monkeypatch):
    """`_prepare_agentic_snapshot` は settings を一度だけ読み、Provider 構築をその同じスナップショットから行う。"""
    calls = {"n": 0}

    def _fake_get_settings(uid):
        calls["n"] += 1
        return {"agent": "codex", "codex_model_provider": "openai"}

    monkeypatch.setattr(RC.store, "get_settings", _fake_get_settings)
    monkeypatch.setattr(RC.store, "_read_system_settings_fresh", lambda: {})
    monkeypatch.setattr(RC, "get_provider", lambda settings, system_settings=None: _FakeAgenticProvider())
    monkeypatch.setattr(RC.agentic_search, "tool_availability",
                        lambda: {"grep": True, "fulltext": True, "graph": True})

    provider, settings, sys_settings, tools_availability = RC._prepare_agentic_snapshot("u1", True, False)

    assert calls["n"] == 1        # settings は一度しか読まない
    assert provider is not None and settings["codex_web_search"] is True
    assert tools_availability == {"grep": True, "fulltext": True, "graph": True}


def test_prepare_agentic_snapshot_for_personal_only_stops_web_search_and_skips_availability(monkeypatch):
    """個人ワークスペースだけのターンは Web 検索を止め、可用性の確認（ES・Neo4j への接続）をしない。"""
    monkeypatch.setattr(RC.store, "get_settings", lambda uid: {"agent": "codex"})
    monkeypatch.setattr(RC.store, "_read_system_settings_fresh", lambda: {})
    monkeypatch.setattr(RC, "get_provider", lambda settings, system_settings=None: _FakeAgenticProvider())
    monkeypatch.setattr(RC.agentic_search, "tool_availability",
                        lambda: (_ for _ in ()).throw(AssertionError("可用性を確認してはいけない")))

    provider, settings, sys_settings, tools_availability = RC._prepare_agentic_snapshot("u1", True, True)

    assert settings["codex_web_search"] is False and tools_availability is None


def test_per_question_reasoning_survives_worker_request_and_overrides_quick():
    from types import SimpleNamespace

    from sherpa.providers.codex import codex_cli

    req = RC.ChatReq(message="質問", reasoning="high", depth_profile="quick")
    wire = RC.chat_run.turn_request(req.message, "w", "u", RC.scope_sel.ALL, False,
                                    depth_profile=req.depth_profile, reasoning=req.reasoning)
    ctx = SimpleNamespace(scope_meta=wire)
    state = SimpleNamespace(_plain=False)
    provider = SimpleNamespace(_reason="medium", _system_settings={})
    codex_cli.resolve_reasoning(provider, ctx, state, {"lens": "investigate"})
    assert state._reason == "high"
