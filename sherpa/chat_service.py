"""チャット・オーケストレーション。会話メッセージ → ルーティング（chat_router）→ 頭脳（provider）→ 答えエンベロープ（見出し＝答え＋するべきこと／本体／出典フッター＝原本 DL）→ 会話に永続（store）。
設計: docs/design/chat.md「1ターンの流れ」
`stream_message` は同じ流れを思考ステップとして逐次 yield する（SSE・右ペインの「思考の流れ」）。レンズ振り分けは利用者に見せず、出典は必ず付けて原本 DL リンクにする。
"""
from __future__ import annotations

import logging
import time

from . import agent_constructs, answer_shape, chat_finalize, chat_trace_cap, research_resume, scope_sel, store
from .agents import AGENT_PROVIDERS
from .providers.base import NO_SCOPE_MESSAGE  # noqa: F401  範囲も個人ワークスペースも無いときの案内（受付も使う）
from .chat_history import HistoryUnavailable, _HISTORY_CHAR_BUDGET, _HISTORY_MSG_CHARS, _HISTORY_TURNS, _HistoryList, _clip_history_msg, _history_pairs  # noqa: F401
from .chat_history import WITHHELD_NOTICE, resumable_session
from .chat_personal import _personal_citations  # noqa: F401
from .chat_finish import fail_before_run, note_stats_unsaved, resolve_used_personal, save_session_id
from .chat_records import _mark_investigation_recorded, _save_investigation_record  # noqa: F401
from .store import investigation_records as store_investigation  # noqa: F401
from .module_entrance import install as _install_entrance
from . import chat_prepare as _prepare

_install_entrance(__name__, "sherpa", {
    "_resolve_lens": "chat_prepare",
    "_build_router": "chat_prepare",
    "_NON_DOC": "chat_prepare",
    "_STREAM_PACE": "chat_prepare",
    "emit_pace": "chat_prepare",
    "_KnownTerms": "chat_prepare",
    "_known_terms": "chat_prepare",
    "_src_url": "chat_prepare",
    "_sources": "chat_prepare",
    "_resolve_scope": "chat_prepare",
    "_impact_overload_result": "chat_prepare",
    "_fixed_lens_result": "chat_prepare",
    "_degrade_overload": "chat_prepare",
    "_prepare_turn_settings": "chat_prepare",
    "_select_provider": "chat_prepare",
    "TARGET_MISMATCH_MESSAGE": "chat_prepare",
    "_plan_send": "chat_prepare",
    "_build_turn_ctx": "chat_prepare",
    "quote": "chat_prepare",
    "agentic_search": "chat_prepare",
    "citations": "chat_prepare",
    "documents": "chat_prepare",
    "scope": "chat_prepare",
    "worlds": "chat_prepare",
    "external_send_review": "chat_prepare",
    "send_target": "chat_prepare",
    "depth_profile_mod": "chat_prepare",
    "layer_mod": "chat_prepare",
    "tools_pref_mod": "chat_prepare",
    "importance": "chat_prepare",
    "Ctx": "chat_prepare",
    "get_provider": "chat_prepare",
    "_clarify_decision": "chat_prepare",
    "_confirm_first_decision": "chat_prepare",
    "_decision_for": "chat_prepare",
    "_extract_slash_lens": "chat_prepare",
    "_heuristic_route": "chat_prepare",
    "_wants_confirm_first": "chat_prepare",
    "GRAPH_OVERLOAD_USER_MESSAGE": "chat_prepare",
    "GRAPH_SCHEMA_ERA_USER_MESSAGE": "chat_prepare",
    "GraphQueryOverloadError": "chat_prepare",
    "GraphSchemaEraError": "chat_prepare",
    "_generation_pred": "chat_prepare",
    "_run_capped": "chat_prepare",
    "_personal_facts": "chat_prepare",
    "_personal_grep_hits": "chat_prepare",
})
del _install_entrance


_log = logging.getLogger("sherpa")


def _audit_chat_turn(uid, conversation_id, settings, *, lens, user_msg_id,
                     assistant_msg_id, world, scope_paths, personal, stopped: bool = False) -> None:
    """1 ターン完了時に監査へ記録する。detail に本文は入れず id とメタだけ持たせ、本文はエクスポート（`GET /admin/audit/export?include_chat_content=1`）が messages 台帳から join して付与する。
    clarify で終わったターンと、途中停止で assistant 未保存のターンは `assistant_msg_id=None` で記録する。停止したターンは detail に `stopped:true` を付ける（停止の終端を受けて assistant を保存した場合はその id を渡す）。
    失敗はチャット本体を止めない（fail-open）。
    """
    # `settings["agent"]` は自由文字列のため、監査 detail には生値でなく allowlist で正規化した値を入れる。
    provider_saved = (settings.get("agent") or agent_constructs.default_agent()).lower()
    provider_saved = provider_saved if provider_saved in AGENT_PROVIDERS else "unknown"
    # 実際にこのターンで使われたプロバイダ（`effective_agent()` 経由）を主フィールド `"provider"`、保存値を副フィールド `"provider_saved"` として両方残す。
    provider = agent_constructs.effective_agent(settings)
    provider = provider if provider in AGENT_PROVIDERS else "unknown"
    try:
        store.audit(uid, "chat.turn", "conversation", f"conv:{conversation_id}",
                   detail={"message_id_user": user_msg_id, "message_id_assistant": assistant_msg_id,
                           "lens": lens, "world": world,
                           "scope_paths": 0 if scope_sel.is_all(scope_paths) else len(scope_paths or []),
                           "scope_source": scope_sel.source_of(scope_paths), "personal": bool(personal),
                           "provider": provider, "provider_saved": provider_saved,
                           "stopped": bool(stopped)},
                   outcome="success", severity="info")
    except Exception as e:
        _log.warning("chat.turn audit write failed (fail-open, chat continues): %s", e)


def _is_stopped_terminal(ev) -> bool:
    """利用者の停止で打ち切った部分回答の終端を判定する。"""
    return (isinstance(ev, dict) and ev.get("type") == "_result"
            and (ev.get("env") or {}).get("_terminal") == "stopped")


def _pop_round_personal(env: dict) -> bool:
    """巡ループが全巡で累積した個人由来／書込フラグ（`_personal_rounds`）を取り出す（内部キー・保存・共有へは残さない）。"""
    return bool(env.pop("_personal_rounds", False))


def _pop_evidence_committed(env: dict, trace_nodes: dict):
    """`env["_evidence_committed"]`（provider が `_result` へ同梱したサイドカー・`providers/base.py::_evidence_committed_node`）を取り出し、`trace_nodes` へ折り込む。
    `_result` を処理（永続化）するのと同じ呼び出しの中でしか呼ばない（独立イベントにすると停止のタイミング次第で孤児になる）。公開 `answer` には残さず、無ければ `None`。
    """
    node = env.pop("_evidence_committed", None)
    if node is not None and node.get("id"):
        trace_nodes[node["id"]] = node
    return node




def _ensure_conversation(conversation_id, message, world, user_id):
    if conversation_id is None:
        conv = store.create_conversation(user_id=user_id, world=world,
                                         title=(message or "").strip()[:40] or "新しい会話")
        return conv["id"]
    return conversation_id




def _save_clarify_message(conversation_id, user_id, settings, message, trace_nodes, ev,
                          user_msg_id, personal, world, scope_meta, t0) -> dict:
    """確認カード（provider が yield する `question` イベント）を assistant メッセージとして永続化する（`_result` に至らず generator を終える経路の保存）。ページを離れて開き直しても後から答えられる。
    content=prompt／answer に question payload／trace はここまでに溜めた思考ノード。
    personal トグル ON のターンは、質問 prompt に個人ヒットの断片が混ざり得るため個人扱いで保存する（会話フラグ `set_contains_personal_workspace`／`_user_msg` の personal 保存は呼び出し側がターン先頭で済ませている）。
    """
    # 巡ループが全巡で累積した個人由来／書込フラグ。確認カードも個人扱いで保存する。内部キーを question payload・配信イベントへ残さないよう、`ev` から一度だけ取り除く。
    if ev.pop("_personal_rounds", False):
        personal = True
    # 会話が既に個人由来（過去ターンに個人行がある）なら、このターンが personal=False でも確認カードと質問行を個人扱いにする（履歴/resume 経由で個人内容が混ざり得るため）。追加読取に失敗したら個人扱いへ倒す（fail-closed）。
    if not personal:
        try:
            personal = bool(store.conversation_is_personal_tainted(conversation_id))
        except Exception:
            personal = True
    if personal:
        store.set_contains_personal_workspace(conversation_id)
        store.set_message_personal(user_msg_id)
    question_payload = {k: v for k, v in ev.items() if k not in ("type", "activity")}
    question_payload.setdefault("original_message", message)  # 再送フォーマット（元の依頼）に使う
    q_answer = {"lens": "clarify", "question": question_payload, "trace_version": 2,
                "scope": dict(scope_meta or {})}  # 開き直し・見出しの復元が answer.scope を読む
    # provider が question イベント経由で運んだ activity（`answer["activity"]` と同じ置き場）。`_finalize_activity_phases` が「provider が作った」経路として扱う（無ければ source:"none" で作り直す）。
    if ev.get("activity") is not None:
        q_answer["activity"] = ev["activity"]
    q_answer["duration_ms"] = round((time.monotonic() - t0) * 1000)
    chat_finalize._finalize_activity_phases(q_answer, q_answer["duration_ms"])
    q_msg = store.add_message(conversation_id, "assistant", ev.get("prompt") or "",
                              lens="clarify",
                              answer=q_answer,
                              trace=chat_trace_cap._cap_trace_v2(trace_nodes),
                              personal=personal)
    # 監査は lens="clarify"。assistant_msg_id は保存した確認カードの message id。
    _audit_chat_turn(user_id, conversation_id, settings, lens="clarify",
                     user_msg_id=user_msg_id, assistant_msg_id=q_msg["id"], world=world,
                     scope_paths=scope_sel.from_meta(scope_meta), personal=personal)
    return q_msg


def _persist_result(ev, *, ctx, message, conversation_id, user_id, settings, world, scope_meta, user_msg,
                    personal, personal_hits, explicit_lens, trace_nodes, recovered_result, t0, sent_to=None, provider=None):
    """provider の `_result` を整えて assistant メッセージとして保存し、監査まで残す。戻り値は (保存した行, 保存後にライブ配信するサイドカー node か None)。"""
    if recovered_result is not None and "codex_result" in ev["env"]:
        recovered_result.update(
            result=ev, trace=trace_nodes,
            personal=bool(personal or personal_hits or ev["env"].get("_personal_rounds")
                          or ev["env"].get("wrote_files") or ev["env"].get("codex_wrote_files")),
            stopped=ev["env"].get("_terminal") == "stopped")
    if explicit_lens in answer_shape.HOW_MODES:
        ev["env"]["how"] = {"mode": explicit_lens, "doc_focus": bool(ctx.doc_focus)}
    env = chat_finalize._finalize(ev["env"], ev["decision"])
    if (sent_to or "").startswith("extension:"):
        env.pop("retry_hints", None)
    # `_result` のサイドカーを trace へ折り込む（孤児イベント防止・永続化後にライブ配信もする）。
    committed_node = _pop_evidence_committed(env, trace_nodes)
    # 終端 4 種の印と巡の個人由来累積（内部キー・保存・共有へは残さない）。
    terminal = env.pop("_terminal", None)
    round_personal = _pop_round_personal(env)
    env["trace_version"] = 2
    # CodexProvider が捕捉/更新した session id を会話に永続化する（次ターンの resume 用）。保存に失敗しても回答は成立させ、継続できないことを注記する。
    save_session_id(conversation_id, env, sent_to)
    if getattr(ctx.history, "withheld", 0) and not ctx.codex_session_id:   # 続けたセッションでは履歴を添えない＝知らせることが無い
        answer_shape.add_notice(env, "history_withheld", WITHHELD_NOTICE)
    # 個人由来の判定・個人ファイルの出典と注記（busy 応答には添付しない）。判定できなければ個人扱いへ倒す。
    used_personal = resolve_used_personal(env, conversation_id, personal=personal,
                                          personal_hits=personal_hits, round_personal=round_personal)
    # 個人コンテンツを使った場合は assistant message 保存の前にフラグを立てる。書き込みに失敗したら再 raise し（fail-closed）、個人内容を含む回答を保存しない。
    if used_personal:
        store.set_contains_personal_workspace(conversation_id)
        store.set_message_personal(user_msg["id"])  # sanitized share: このターンの質問も個人扱い

    env["duration_ms"] = round((time.monotonic() - t0) * 1000)
    chat_finalize._finalize_activity_phases(env, env["duration_ms"])
    env["user_message_id"] = user_msg["id"]
    if settings.get("method"):
        env["method"] = settings["method"]
    investigation_record = ev.get("investigation_record")
    research_resume.remember(investigation_record, user_id, conversation_id, sent_to, scope_meta,
                             used_personal or terminal == "stopped", provider)
    from . import research_followup
    research_followup.remember(investigation_record, user_id, conversation_id, sent_to, scope_meta,
                               provider, not used_personal and terminal != "stopped" and not personal)
    if env.get("method") and not investigation_record:
        investigation_record = {"extras": {"ledger": "none"}}
        env.setdefault("investigation", {})
    _mark_investigation_recorded(env, investigation_record)
    msg = store.add_message(conversation_id, "assistant", env["headline"],
                            lens=ev["decision"]["lens"], route=env["route"], answer=env,
                            trace=chat_trace_cap._cap_trace_v2(trace_nodes),
                            personal=used_personal)
    msg = answer_shape.drop_internal_answer(note_stats_unsaved(msg))  # 回答の内部の欄は DB にだけ残し、回答のイベントには出さない
    if recovered_result is not None and recovered_result.get("result") is ev:
        recovered_result["saved_message"] = msg
    noted = _save_investigation_record(investigation_record, msg["id"], conversation_id, msg)
    if noted is not None:
        msg = noted
        if recovered_result is not None and recovered_result.get("result") is ev:
            recovered_result["saved_message"] = msg
    # 停止終端は監査も停止として残す（assistant は保存済み）。
    _audit_chat_turn(user_id, conversation_id, settings,
                     lens=("stopped" if terminal == "stopped" else ev["decision"]["lens"]),
                     user_msg_id=user_msg["id"], assistant_msg_id=msg["id"], world=world,
                     scope_paths=scope_sel.from_meta(scope_meta), personal=used_personal,
                     stopped=(terminal == "stopped"))
    return msg, committed_node


def _open_turn(conversation_id, *, user_id, settings, sys_settings, provider, web_search, tools_availability,
               personal, personal_only) -> dict:
    """質問を保存する前の準備。送り先を決め、その送り先へ添えてよい履歴と、続けてよい Codex のセッションを読む。
    `stop_headline` が None でなければ、AI を呼ばずに止める（履歴の読み取りの失敗・範囲なし・外部への送信の確認待ちなど）。
    `drop_session` が真なら、質問の保存と同じトランザクションで前のセッションの番号を消す。
    設計: docs/design/chat.md「接続先をまたぐ会話」
    """
    # ① 範囲も個人ワークスペースも無いターンは何も送らない（送り先を決めない）② 送り先を決める ③ 履歴 ④ セッション
    plan = None
    if not (personal_only and not personal):
        plan = _prepare._plan_send(user_id, settings, sys_settings, provider, web_search=web_search,
                          tools_availability=tools_availability, personal_only=personal_only)
    target = plan["target"] if plan else None
    turn = {"settings": plan["settings"] if plan else settings, "sys_settings": plan and plan["sys_settings"],
            "tools_availability": plan and plan["tools_availability"], "provider": plan and plan["provider"],
            "target": target, "history": None, "session_id": None, "usage_prev_total": None,
            "drop_session": False, "stop_headline": None}
    # 履歴は現在の質問を保存する前に取得する（in-flight の質問を履歴に含めない）。
    try:
        turn["history"] = _history_pairs(conversation_id, target)
    except HistoryUnavailable as e:
        turn["stop_headline"] = str(e)
        return turn
    if plan is None:
        turn["stop_headline"] = NO_SCOPE_MESSAGE  # 範囲も個人ワークスペースも選ばれていない＝モデルへ何も送らず案内して止める
        return turn
    # Codex ネイティブ resume 用: 続けてよい codex_session_id と、直近 assistant メッセージが記録した Codex 累計 usage（resume ターンの usage をターン差分にする前ターン値）。続けないときは前ターン値も渡さない。
    turn["session_id"], turn["drop_session"] = resumable_session(conversation_id, target)
    turn["stop_headline"] = plan["held"]
    if turn["stop_headline"] is None and not turn["drop_session"]:
        turn["usage_prev_total"] = store.get_codex_usage_total(conversation_id)
    return turn


def _question_event(ev, message, target):
    if (target or "").startswith("extension:"):
        return {**ev, "extension_only": True, "original_message": ""}
    return {**ev, "original_message": message}


def _turn_scope(turn, message, world, scope_paths, layer, lens_source, lens_block, depth_profile, tools,
                tools_explicit, reasoning):
    """再開判定と調査に同じ範囲・設定を使う。"""
    if turn["stop_headline"] is not None:
        return None
    scope = _prepare._resolve_scope(message, world, scope_paths, layer, lens_source, lens_block,
                                    turn["settings"]["codex_web_search"], depth_profile, tools, tools_explicit)
    if reasoning is not None:
        scope["reasoning"] = reasoning
    return scope


def _turn_terms(session, world, personal_only, tools, tools_availability):
    if personal_only or (tools or {}).get("graph") is False:
        return []
    elif (tools_availability or {}).get("graph") is False:
        known = _prepare._KnownTerms()
        known.failed = True
        return known
    return _prepare._known_terms(session, world)


def stream_message(session, message, world="v1",
                   conversation_id=None, user_id="admin", scope_paths=None, layer=None, lens=None,
                   personal=False, users_dir="data/users", stop_event=None,
                   on_user_saved=None, web_search=False, depth_profile=None, tools=None,
                   tools_explicit=None, tools_availability=None, provider=None, settings=None,
                   sys_settings=None, recovered_result=None, doc_focus=False, reasoning=None):
    """思考イベントを逐次 yield する（SSE）。頭脳は provider（差し替え可能）で、UI/プロトコルは不変。
    provider が `node`（動的に何個でも）を流し、最後に内部 `_result` を返す。本関数は会話の用意・永続だけを担い、`_result` を `answer` イベントに変換して返す。
    - `scope_paths`: 検索の対象。`scope.ALL`（全体）・フォルダの list（部分選択）・空／`None`（未選択＝共有資料を見ない。`personal` が無ければ回答を始めず範囲を選ぶよう案内して止める）。`layer`（既定 `None`＝`"both"`）: 探す対象。`lens`（既定 `None`＝自動）: 調べ方の明示指定で、メッセージ先頭のスラッシュ接頭辞が優先する（`_resolve_lens`）。
    - `personal=True`: 共有 KB に加え本人の個人ファイルも参照する（Codex は名前の一覧と道具で探して読み、道具を持たない頭脳は質問の文で grep したヒットを事実+引用に含める）。資料参照オフでは Codex（サンドボックス有効）だけが個人ファイルの道具だけを持つ形で読み、他の頭脳は素の会話。個人ファイルは ES/Neo4j に入れず、本人のみ参照可。
    - `web_search=False`（既定）: このチャットで Codex の Web 検索を希望するか。保存済みの個人設定 `codex_web_search` は実行には使わず、この値で上書きしてから provider を選ぶ。
    - `depth_profile`（既定 `None`＝`"standard"`）: 調べる深さ。agentic 探索の反復・ヒット上限・探索深さ・Codex 推論に倍率で効く。
    - `doc_focus`（既定 False）: 資料を中心に調べる指定。`investigate` のターンだけ Codex への指示に効く（`Ctx.doc_focus`）。
    - `tools`（既定 `None`＝全 ON）: 検索経路トグル。agentic 探索が提示する grep/es_search/graph_neighbors を絞る（Codex は対象外）。
    - `tools_availability`（既定 `None`＝自分で計算）: 呼び出し元（`routers/chat.py`）が受付時の 422 判定と同時に計算した可用性 snapshot。渡されたらそれを使う（受付時と実行時で可用性が食い違わないように）。
    - `provider`/`settings`/`sys_settings`（既定 `None`＝自分で用意）: 呼び出し元が受付段階で組み立てた同一の Provider／ユーザ設定／システム設定を実行本体まで渡す。別々に読み直すと、受付時の接続先検証と実行時の provider が別世代の設定を使い得る。
    - `stop_event`: セットされたら頭脳の停止の終端を待つ。終端が返ればその assistant メッセージと所要時間を通常の完了と同じく保存・配信し、終端が無いまま終われば `{"type":"stopped"}` を返して assistant は保存しない（user メッセージは冒頭で保存済みで、次の質問はそのまま会話を続けられる）。
    - `on_user_saved(message_id, personal)`（省略可）: このターンの user 行を保存した直後に同期で 1 回呼ぶ。呼び出し元が「どの user 行が自分のターンか」を本文一致で推測せずに済む（同文の並走ターンを取り違えない・`chat_run.py::_persist_turn_crash`）。yield イベントとは別チャネル。
    """
    _t0 = time.monotonic()  # 1 ターンの所要時間の起点（answer.duration_ms へ埋め込む）。
    explicit_lens, lens_source, lens_block, message = _prepare._resolve_lens(lens, message)
    conversation_id = _ensure_conversation(conversation_id, message, world, user_id)
    personal_only = scope_sel.is_none(scope_paths)  # 共有資料を見ない（個人ワークスペースだけ・Web 検索と Neo4j も使わない）
    web_search = bool(web_search) and not personal_only
    turn = _open_turn(conversation_id, user_id=user_id, settings=settings, sys_settings=sys_settings,
                      provider=provider, web_search=web_search, tools_availability=tools_availability,
                      personal=personal, personal_only=personal_only)
    scope_meta = _turn_scope(turn, message, world, scope_paths, layer, lens_source, lens_block, depth_profile,
                             tools, tools_explicit, reasoning)
    research_resume.prepare(turn, message, user_id, conversation_id, scope_meta, personal, stop_event, explicit_lens)
    explicit_lens = turn.get("resume_lens", explicit_lens)
    if turn["stop_headline"] is not None:
        yield from fail_before_run(conversation_id=conversation_id, user_id=user_id, headline=turn["stop_headline"],
                                   settings=turn["settings"] or store.get_settings(user_id), message=message,
                                   personal=personal, world=world, scope_meta=None, on_user_saved=on_user_saved,
                                   drop_session=turn["drop_session"])
        return
    history, codex_session_id, codex_usage_prev_total = turn["history"], turn["session_id"], turn["usage_prev_total"]
    settings, sys_settings, tools_availability = turn["settings"], turn["sys_settings"], turn["tools_availability"]
    # 守ること: トグル ON のターンは、質問を保存する前に会話を個人扱いにし、質問も個人扱いで保存する（in-flight で共有されても質問が漏れない／clarify で `_result` に至らなくても未マークにならない）。
    # 送り先は差し替えの後に決めた印で質問と一緒に残し、続けない前のセッションの番号は同じトランザクションで消す。
    if personal:
        store.set_contains_personal_workspace(conversation_id)
    _user_msg = store.add_message(conversation_id, "user", message, personal=personal,
                                  sent_to=turn["target"] or _prepare.send_target.UNSENT, drop_session=turn["drop_session"])
    if on_user_saved is not None:
        on_user_saved(_user_msg["id"], personal)
    # フロントの階層描画は trace_version=2 のターンにだけ適用する。`env["trace_version"]` は `_result` 到達時にしか分からないため先頭で 1 回マーカーを流す。
    # 出来事の列（`store.chat_events`）は先頭イベントを位置だけで保護するため、このマーカーは件数/バイト上限で間引かれない。会話作成・質問保存の後に出す（この境界を変えない）。
    yield {"type": "trace_meta", "trace_version": 2}
    known = _turn_terms(session, world, personal_only, tools, tools_availability)
    _provider = turn["provider"]
    ctx, personal_hits = _prepare._build_turn_ctx(
        message, world, user_id=user_id, personal_only=personal_only, personal=personal, users_dir=users_dir,
        stop_event=stop_event, scope_meta=scope_meta, known=known, settings=settings, explicit_lens=explicit_lens,
        doc_focus=doc_focus, history=history, conversation_id=conversation_id, codex_session_id=codex_session_id,
        codex_usage_prev_total=codex_usage_prev_total, tools_availability=tools_availability, t0=_t0,
        presearch=not getattr(_provider, "uses_personal_tools", lambda: False)())
    # 「思考の流れ」を `messages.trace` に保存する。node は id 単位で更新され得るため id で dedup し、最終状態のみ保持する。question は別カードで表示するため含めない。
    trace_nodes, _stopped_pending = {}, False  # `_stopped_pending`: 停止を検知したが停止終端（未完了回答）をまだ受け取っていない状態
    for ev in _prepare._degrade_overload(_provider.run(ctx), message, world, scope_meta):
        if stop_event is not None and stop_event.is_set() and not _is_stopped_terminal(ev):
            if ev.get("type") == "_result" and "codex_result" in ev["env"]:
                ev["env"].update(_terminal="stopped", stopped_by_user=True, completion="stopped")
                answer_shape.add_notice(ev["env"], "stopped", answer_shape.stop_notice(stop_event))
            else:
                # 停止後は停止の終端までイベントを受け取り続ける。
                _stopped_pending = True
                continue
        if ev["type"] == "_result":
            _stopped_pending = False
            if getattr(known, "failed", False):
                ev["env"].setdefault("graph_degraded", "graph_unavailable")
            msg, committed_node = _persist_result(
                ev, ctx=ctx, message=message, conversation_id=conversation_id, user_id=user_id,
                settings=settings, world=world, scope_meta=scope_meta, user_msg=_user_msg,
                personal=personal, personal_hits=personal_hits, explicit_lens=explicit_lens,
                trace_nodes=trace_nodes, recovered_result=recovered_result, t0=_t0, sent_to=turn["target"],
                provider=_provider)
            # 永続化（`store.add_message`）が成功した後にだけライブ配信する（保存が確定してから画面に見せる）。
            if committed_node is not None:
                yield committed_node
            yield {"type": "answer", "conversation_id": conversation_id, "message": msg}
        elif ev["type"] == "question":
            ev = _question_event(ev, message, turn["target"])
            _save_clarify_message(conversation_id, user_id, settings, message, trace_nodes,
                                  ev, _user_msg["id"], personal, world, scope_meta, _t0)
            yield {**ev, "conversation_id": conversation_id}
        else:
            if ev.get("type") == "node" and ev.get("id"):
                trace_nodes[ev["id"]] = ev
            yield ev
    if _stopped_pending:
        # 停止終端が来ないまま provider が終えた場合、assistant は永続せず、clarify と同格に監査へ残す（`message_id_assistant=None`・`stopped:true`）。
        _audit_chat_turn(user_id, conversation_id, settings, lens="stopped",
                         user_msg_id=_user_msg["id"], assistant_msg_id=None, world=world,
                         scope_paths=scope_sel.from_meta(scope_meta), personal=personal,
                         stopped=True)
        yield {"type": "stopped", "conversation_id": conversation_id}
