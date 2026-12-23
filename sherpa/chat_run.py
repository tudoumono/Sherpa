"""回答の実行の本体（1 ターンを背景で流す関数の組み立てと、実行が例外で終わったときの保存）。受付（`routers/chat.py`）から呼ばれる。
設計: docs/design/chat.md「停止と同時実行」
"""
from __future__ import annotations

import contextlib
import json
import logging
import threading

from sherpa import answer_shape, infinity_keys, keys, scope_sel, send_target, store
from sherpa import stop_kind as stop_kind_mod
from sherpa.chat_service import _save_investigation_record, stream_message
from sherpa.runtime_deps import _USERS_DIR, neo4j_session
from sherpa.store import chat_runs, external_send

_log = logging.getLogger("sherpa")

# 依頼の中身に入れない設定の欄（鍵）。実行の側が `store.get_key_settings` で読み直す。
_KEY_SETTING_FIELDS = frozenset(keys._KEY_FIELD.values())

# チャットターンのバックグラウンド実行。送信するとサーバ側の background thread としてターンを起動し、HTTP 接続（SSE 購読）の有無と無関係に完走・DB 永続する。
# 設計: docs/design/chat.md「停止と同時実行」


def _persist_turn_crash(conversation_id: int, message: str, uid: str, world: str,
                        personal: bool, exc: Exception, *,
                        lens: str | None = None,
                        saved_user_id: int | None = None, saved_user_personal: bool | None = None,
                        recovered_result: dict | None = None) -> dict | None:
    """例外時に、回収済みの部分回答または本文なしのエラーを保存して返す。
    設計: docs/design/chat.md「仕上げと保存」
    """
    if recovered_result and recovered_result.get("saved_message"):
        return recovered_result["saved_message"]
    user_msg_id = None
    user_msg_personal = personal
    assistant_msg_id = None

    # personal ターンは user メッセージ保存の成否と無関係に会話フラグを立てる（冪等・fail-closed。受領共有は会話フラグだけでブロックしているため）。
    if personal:
        try:
            store.set_contains_personal_workspace(conversation_id)
        except Exception as flag_exc:
            _log.warning("turn crash personal flag set failed (best-effort): %s", flag_exc)

    # (a) このターンの user メッセージ ID を確定する。失敗したら (b)(c) は行わない（ID が無いまま assistant 行・監査を作ると別ターンへ誤って紐付けうるため・fail-closed）。
    try:
        if saved_user_id is not None:
            user_msg_id = saved_user_id
            user_msg_personal = bool(saved_user_personal)
        else:
            saved_user = store.add_message(conversation_id, "user", message, personal=personal,
                                           sent_to=send_target.UNSENT)  # 質問を保存する前に落ちた＝送っていない
            user_msg_id = saved_user["id"]
            user_msg_personal = personal
    except Exception as persist_exc:
        _log.warning("turn crash user message persistence failed (best-effort, "
                    "original error still re-raised): %s", persist_exc)
        return

    # ② 回収済みの回答またはエラーを保存する。
    try:
        headline = f"エラーが発生しました（{type(exc).__name__}）。もう一度お試しください。"
        crash_lens = lens  # 意図の判定前に落ちたときは "chat" で偽装せず None（調べる回答の分母から漏らさない）
        env = {"lens": crash_lens, "headline": headline, "summary": {"total": 0}, "data": {}, "sources": [],
               "completion": "failed", "agentic_failure": "error"}
        answer_shape.seal(env)
        # provider.run() が通信例外で落ちた honest failure の経路。例外の型だけで timeout／transport_error を判別する（`_finalize` を経由しないため `stop_kind_mod.from_exception` を直接使う）。それ以外の例外型は `stop_kind` を立てず NULL のままにする。
        _crash_stop_kind = stop_kind_mod.from_exception(exc)
        if _crash_stop_kind:
            env["stop_kind"] = _crash_stop_kind
        trace = None
        record = None
        if recovered_result and recovered_result.get("result"):
            result = recovered_result["result"]
            env = dict(result["env"])
            notice = f"回答の処理または保存でエラーが発生しました（{type(exc).__name__}）。回収済みの回答を残しています。"
            answer_shape.add_notice(env, "recovered_error", notice)
            stopped = recovered_result.get("stopped")
            env["completion"] = "stopped" if stopped else "partial"
            env["stop_kind"] = "stopped_by_user" if stopped else (_crash_stop_kind or "codex_partial")
            for key in ("_terminal", "_personal_rounds", "_evidence_committed"):
                env.pop(key, None)
            crash_lens = result["decision"]["lens"]
            env["lens"] = crash_lens
            record = result.get("investigation_record")
            from sherpa.chat_service import _mark_investigation_recorded
            from sherpa.chat_trace_cap import _cap_trace_v2
            _mark_investigation_recorded(env, record)
            trace = _cap_trace_v2(recovered_result.get("trace") or {})
            user_msg_personal = bool(user_msg_personal or recovered_result.get("personal")
                                     or store.conversation_is_personal_tainted(conversation_id))
            if user_msg_personal:
                store.set_contains_personal_workspace(conversation_id)
                store.set_message_personal(user_msg_id)
            answer_shape.seal(env)
            headline = env["headline"]
        if user_msg_id is not None:
            env["user_message_id"] = user_msg_id
            if record is None:
                record = {"extras": {"ledger": "none"}}
                env.setdefault("investigation", {})["recorded"] = True
        saved_assistant = store.add_message(conversation_id, "assistant", headline, lens=crash_lens,
                                            route=env.get("route"), trace=trace,
                                            answer=env, personal=user_msg_personal)
        saved_assistant = _save_investigation_record(record, saved_assistant["id"], conversation_id) or saved_assistant
        assistant_msg_id = saved_assistant["id"]
    except Exception as persist_exc:
        _log.warning("turn crash assistant message persistence failed (best-effort, "
                    "original error still re-raised): %s", persist_exc)

    # ③ 監査を保存する。
    try:
        store.audit(uid, "chat.turn", "conversation", f"conv:{conversation_id}",
                   detail={"lens": "error", "world": world, "error": type(exc).__name__,
                           "message_id_user": user_msg_id, "message_id_assistant": assistant_msg_id,
                           "personal": user_msg_personal},
                   outcome="error", severity="warning")
    except Exception as audit_exc:
        _log.warning("turn crash audit failed (best-effort): %s", audit_exc)

    return saved_assistant if assistant_msg_id is not None else None


@contextlib.contextmanager
def _chat_session(scope_paths, tools, availability):
    """起点語の取得まで任意のグラフ接続を遅らせる。明示指定の開始エラーは伝播する。"""
    graph = (tools or {}).get("graph")
    if scope_sel.is_none(scope_paths) or graph is False:
        yield None
    elif graph is True:
        with neo4j_session() as session:
            yield session
    else:
        with contextlib.ExitStack() as stack:
            class Hints:
                def run(self, *args, **kwargs):
                    session = stack.enter_context(neo4j_session())
                    return session.run(*args, **kwargs)

            yield Hints() if (availability or {}).get("graph", True) else None


def _turn_run_fn(message: str, world: str, uid: str,
                 scope_paths, personal: bool, layer: str = "both",
                 lens: str | None = None, web_search: bool = False, doc_focus: bool = False,
                 depth_profile: str = "standard", tools: dict | None = None, reasoning: str | None = None,
                 tools_explicit: list | None = None,
                 tools_availability: dict | None = None,
                 provider=None, settings: dict | None = None, sys_settings: dict | None = None):
    """バックグラウンド実行本体を作る（conversation_id 確定後に呼ばれるファクトリ）。`scope_paths` は `scope.ALL`・フォルダの list・空（未選択）で、未選択（個人ワークスペースだけ）のときは neo4j_session を開かない。
    `web_search`・`depth_profile`・`tools`・`tools_explicit` は `ChatReq` の値をそのまま転送する。
    `tools_availability`・`provider`/`settings`/`sys_settings`（既定 `None`）: そのまま `stream_message` へ転送する。回答のワーカーからは `run_fn_factory_from_request` が `provider=None` と依頼の中身の写し（鍵の欄は読み直し）で呼ぶ。
    """
    def make_run(conversation_id: int):
        def run(stop_event: threading.Event, emit) -> None:
            # このターン自身が保存した user 行の id/personal を `stream_message` から直接受け取る（本文一致で推測しない）。
            saved_user: dict = {}
            recovered: dict = {}

            def _on_user_saved(message_id, is_personal):
                saved_user["id"] = message_id
                saved_user["personal"] = is_personal

            try:
                with _chat_session(scope_paths, tools, tools_availability) as s:
                    for evt in stream_message(s, message, world,
                                              conversation_id=conversation_id,
                                              scope_paths=scope_paths, layer=layer, lens=lens,
                                              user_id=uid, personal=personal,
                                              users_dir=str(_USERS_DIR), stop_event=stop_event,
                                              on_user_saved=_on_user_saved, web_search=web_search,
                                              doc_focus=doc_focus,
                                              depth_profile=depth_profile, tools=tools, reasoning=reasoning,
                                              tools_explicit=tools_explicit,
                                              tools_availability=tools_availability,
                                              provider=provider, settings=settings, sys_settings=sys_settings,
                                              recovered_result=recovered):
                        emit(evt)
                        if evt.get("type") == "answer" and recovered:
                            recovered["delivered"] = True
            except chat_runs.TurnNotOwned:
                raise   # もう自分のターンでない＝失敗の回答も監査も残さない
            except Exception as e:
                # `neo4j_session()`/`stream_message` 自体が例外を投げて DB に何も残らないことがあるため、`on_user_saved` が発火済みなら `_persist_turn_crash` にその id を再利用させ、未発火なら新規に保存する（best-effort で永続してから re-raise する）。
                partial = _persist_turn_crash(conversation_id, message, uid, world, personal, e,
                                    lens=lens,
                                    saved_user_id=saved_user.get("id"),
                                    saved_user_personal=saved_user.get("personal"),
                                    recovered_result=recovered)
                if partial is not None and recovered and not recovered.get("delivered"):
                    emit({"type": "answer", "conversation_id": conversation_id, "message": partial})
                raise
        return run
    return make_run


def _without_keys(snapshot: dict | None) -> dict | None:
    # Infinity の鍵は回答の実行で使わないので、抜いたまま読み直さない。
    omitted = _KEY_SETTING_FIELDS | {external_send.KEY, infinity_keys.SETTING}
    return None if snapshot is None else {k: v for k, v in snapshot.items() if k not in omitted}


def turn_request(message: str, world: str, uid: str,
                 scope_paths, personal: bool, *, layer: str = "both",
                 lens: str | None = None, web_search: bool = False, doc_focus: bool = False,
                 depth_profile: str = "standard", tools: dict | None = None, reasoning: str | None = None,
                 tools_explicit: list | None = None, tools_availability: dict | None = None,
                 settings: dict | None = None, sys_settings: dict | None = None) -> dict:
    """受付の引数から依頼の中身を作る（JSON にして戻した辞書）。頭脳は入れず、設定の写しから鍵の欄を抜く。
    JSON にできない値が混ざっていれば例外（`TypeError`／`ValueError`）。
    設計: docs/design/chat.md「1ターンの流れ」
    守ること: 鍵の値を入れない。
    """
    request = {"message": message, "world": world, "uid": uid, **scope_sel.to_wire(scope_paths),
               "personal": personal, "layer": layer, "lens": lens,
               "web_search": web_search, "doc_focus": doc_focus, "depth_profile": depth_profile,
               "tools": tools, "tools_explicit": tools_explicit, "tools_availability": tools_availability,
               "settings": _without_keys(settings), "sys_settings": _without_keys(sys_settings)}
    if reasoning is not None:
        request["reasoning"] = reasoning
    return json.loads(json.dumps(request, ensure_ascii=False, allow_nan=False))


def run_fn_factory_from_request(request: dict):
    """依頼の中身から実行の本体を作る（回答のワーカーが取り出した行の `request` から呼ぶ）。
    ① 鍵と移行時の送信確認を読み直して設定の写しに足す ② 頭脳は渡さず（`provider=None`）、`stream_message` が受付と同じ関数で作り直す。
    設計: docs/design/chat.md「1ターンの流れ」
    """
    def make_run(conversation_id: int):
        settings, sys_settings = request["settings"], request["sys_settings"]
        if settings and settings.get("method_id"):
            from sherpa import chat_methods
            settings, sys_settings = chat_methods.for_worker(
                request["uid"], settings, not (request["scope_all"] or request["scope_paths"]))
        elif settings is not None or sys_settings is not None:
            endpoint_fields = {"openai_endpoint_kind", "openai_base_url", "openai_auth_header"}
            user_keys, system_keys = store.get_key_settings(
                request["uid"], _KEY_SETTING_FIELDS | endpoint_fields | {external_send.KEY, keys.KEY_TARGET_FIELD,
                                                                        "ai_registry", "codex_image_input", "cloud_connection_removed"})
            if sys_settings is not None and system_keys.get("openai_api_key"):
                target = keys.central_key_target(system_keys)
                if not keys.key_usable_for(target, sys_settings):
                    raise keys.InvalidCloudProviderConfigError("AI の接続先が変わりました。質問を送り直してください。")
                system_keys[keys.KEY_TARGET_FIELD] = target
            for field in endpoint_fields:
                system_keys.pop(field, None)
            settings = None if settings is None else {**settings, **user_keys}
            sys_settings = None if sys_settings is None else {**sys_settings, **system_keys}
            if (sys_settings or {}).get("ai_registry"):
                from sherpa import chat_methods
                chat_methods.check_queued_default(request["uid"], sys_settings, settings,
                                                  not (request["scope_all"] or request["scope_paths"]))
        message = request["message"]
        if request.get("extension"):
            from sherpa import chat_extensions
            message, settings = chat_extensions.prepare(request, settings)
        return _turn_run_fn(message, request["world"], request["uid"],
                            scope_sel.from_wire(request["scope_paths"], request["scope_all"]),
                            request["personal"], layer=request["layer"],
                            lens=request["lens"], web_search=request["web_search"],
                            doc_focus=request["doc_focus"], depth_profile=request["depth_profile"],
                            reasoning=request.get("reasoning"), tools=request["tools"], tools_explicit=request["tools_explicit"],
                            tools_availability=request["tools_availability"],
                            provider=None, settings=settings, sys_settings=sys_settings)(conversation_id)
    return make_run
