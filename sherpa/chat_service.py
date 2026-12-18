"""チャット・オーケストレーション。会話メッセージ → ルーティング（chat_router）→ 頭脳（provider）→ 答えエンベロープ（見出し＝答え＋するべきこと／本体／出典フッター＝原本 DL）→ 会話に永続（store）。
設計: docs/design/chat.md「1ターンの流れ」
`stream_message` は同じ流れを思考ステップとして逐次 yield する（SSE・右ペインの「思考の流れ」）。レンズ振り分けは利用者に見せず、出典は必ず付けて原本 DL リンクにする。
"""
from __future__ import annotations

import logging
import time
from urllib.parse import quote

from . import agent_constructs, agentic_search, answer_shape, chat_finalize, chat_trace_cap, citations, documents, scope, scope_sel, store, worlds
from . import external_send_review, send_target
from . import depth_profile as depth_profile_mod
from . import layer as layer_mod
from . import tools_pref as tools_pref_mod
from .ingest import importance
from .agents import AGENT_PROVIDERS, Ctx, get_provider
from .providers.base import NO_SCOPE_MESSAGE  # noqa: F401  範囲も個人ワークスペースも無いときの案内（受付も使う）
from .chat_router import clarify_decision as _clarify_decision
from .chat_router import confirm_first_decision as _confirm_first_decision
from .chat_router import decision_for as _decision_for
from .chat_router import extract_slash_lens as _extract_slash_lens
from .chat_router import route as _heuristic_route
from .chat_router import wants_confirm_first as _wants_confirm_first
from .ingest.world_neo4j import (
    GRAPH_OVERLOAD_USER_MESSAGE,
    GRAPH_SCHEMA_ERA_USER_MESSAGE,
    GraphQueryOverloadError,
    GraphSchemaEraError,
    _generation_pred,
)
from .lens_service import _run_capped
from .chat_history import HistoryUnavailable, _HISTORY_CHAR_BUDGET, _HISTORY_MSG_CHARS, _HISTORY_TURNS, _HistoryList, _clip_history_msg, _history_pairs  # noqa: F401
from .chat_history import WITHHELD_NOTICE, resumable_session
from .chat_personal import _personal_citations, _personal_facts, _personal_grep_hits  # noqa: F401
from .chat_finish import fail_before_run, note_stats_unsaved, resolve_used_personal, save_session_id
from .chat_records import _mark_investigation_recorded, _save_investigation_record  # noqa: F401
from .store import investigation_records as store_investigation  # noqa: F401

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


def _resolve_lens(lens, message):
    """調べ方の明示指定を解決する。優先順位: スラッシュ接頭辞（1 回限り）＞ `ChatReq.lens`（調べ方ブロックの明示選択）＞自動。
    返り値 `(explicit_lens, lens_source, lens_block, message)`。`explicit_lens` は `_build_router()` へ渡す値（`None`＝自動判定）。スラッシュ接頭辞は本文から取り除いた `message` を返す。
    `lens_block` は `lens` の継続設定を正規化した値（`None`/`"auto"` は `None`）で、スラッシュで上書きされても `_resolve_scope()` の `lens_block` として持ち越す。
    """
    lens_block = lens if lens and lens != "auto" else None
    slash_lens, stripped = _extract_slash_lens(message)
    if slash_lens:
        return slash_lens, "slash", lens_block, stripped
    if lens_block:
        return lens_block, "explicit", lens_block, message
    return None, "auto", lens_block, message


def _build_router(known, settings, can_ask, explicit_lens=None, scope_meta=None, doc_focus=False):
    """調べ方のルータ。手がかり語で確定 →（曖昧）確認カード、確認できないときは qa。
    - per-turn memoize: 同一ターンで route が複数回呼ばれても同じ判定を返す。`can_ask` はストリーミングのみ True（非対話は qa fallback）。
    - `explicit_lens`（調べ方ブロックの明示指定・スラッシュ接頭辞含む）が非 None なら手がかり語の判定を飛ばし `chat_router.decision_for()` で直接組み立てる。「確認してから進めて」（`_wants_confirm_first`）は明示指定より優先する例外。
    - `scope_meta`: 確認カードの payload へ解決済みの探す対象・範囲・`lens_source`／`lens_block`／`tools` を載せる。回答の再送時に既存の経路へ 1 回だけ戻すための情報で、判定には使わない。
    """
    cache: dict = {}

    def _route(message):
        if message in cache:
            return cache[message]
        # 「確認してから進めて」は provider に入る前に確認カードを出す決定的ガード（既存 clarify と同経路）。確認ID 付き（回答の再送）では発動しない。`can_ask=False` は通常判定へ委ねる。
        if can_ask and _wants_confirm_first(message):
            sm = scope_meta or {}
            d = _confirm_first_decision(message, lens=explicit_lens, layer=sm.get("layer"),
                                        scope_paths=scope_sel.from_meta(sm),
                                        lens_source=sm.get("lens_source"), lens_block=sm.get("lens_block"),
                                        tools=sm.get("tools"), doc_focus=doc_focus)
            cache[message] = d
            return d
        if explicit_lens:  # 調べ方の明示指定＝手がかり語の判定を飛ばす
            d = _decision_for(explicit_lens, message, known, reason="明示指定")
            cache[message] = d
            return d
        d = _heuristic_route(message, known_terms=known)
        if not d.get("confident"):
            if not can_ask:
                # 確認できないターン（個人ワークスペースだけ・非対話）は確認を挟まず qa に固定する。
                d = _decision_for("qa", message, known, reason="曖昧なため既定（検索）")
            else:
                d = _clarify_decision(message)  # 本人に確認（ask_user と同経路）
        cache[message] = d
        return d

    return _route

# 出典に出さない内部来歴マーカー（DL できる文書ではない）。`scope.NON_DOC` と共有する。
_NON_DOC = scope.NON_DOC


_STREAM_PACE = 0.35  # 思考ステップ表示の間隔（秒）。テストは 0


def emit_pace() -> float:
    """思考ステップの間隔（秒）。テストは `_STREAM_PACE` を 0 にして即時。"""
    return _STREAM_PACE


class _KnownTerms(list):
    """起点語ヒント。グラフの照会が失敗して空で続行したときは `failed` が真（回答冒頭の告知に使う）。"""
    failed = False


def _known_terms(session, world) -> list:
    """起点語抽出のヒント（world 内の全ノード名）。共有資料を見る全チャットが通るため、`lens_service._run_capped`（timeout→空リスト・緊急天井→部分リストの warning 付き縮退）を再利用する。
    ルーティング補助のヒントなので、厳密解は不要でソフト縮退のままでよい。返却形は name 文字列のリスト。
    """
    try:
        rows = _run_capped(
            session, "OPTIONAL MATCH (gm:SherpaMeta {world_id:$v}) WITH gm "
                     "MATCH (n:Entity {world_id:$v}) "
                     f"WHERE {_generation_pred('n')} RETURN DISTINCT n.name AS name",
            log_world=world, v=world,
        )
    except Exception as e:
        # 認証・権限・接続断など種類を問わず、ターン全体を落とさず空で続ける（落とすとグラフ不調時の直読へ到達できない）。
        _log.warning("起点語ヒントの取得に失敗（グラフ不調・空で続行・world=%s）: %s",
                    world, type(e).__name__)
        failed = _KnownTerms()
        failed.failed = True
        return failed
    return [r["name"] for r in rows if r["name"]]


def _src_url(doc: str, world: str, modified_at: str | None = None) -> dict:
    """出典 1 件 → 原本 DL リンク（doc は rel_path で slash を含むため query で渡す）。
    資料フォルダ直下のフォルダ（世代）は doc から、原本の更新時刻は `modified_at`（省略可）から `generation`/`modified_at` として足す（取れた欄だけ）。
    """
    return citations.with_provenance(
        {"doc_id": doc,
         "download_url": f"/documents/download?world={quote(world)}&rel={quote(doc, safe='')}"},
        modified_at)


def _sources(docs, world, scope_paths=None) -> list:
    """出典の一覧。管理者の除外の資料は載せず、利用者の範囲の外にある「範囲の外でも読む」優先の資料には `note` を付ける。"""
    from . import path_rules
    rules = path_rules.rules_for(world)
    seen, filtered = set(), []
    for d in docs:
        if (d and d not in seen and d not in _NON_DOC  # 内部来歴は出典に出さない
                and not importance.is_importance_control_path(d)  # 重要度設定ファイル自体は出典に出さない
                and not rules.excluded(d)):  # 管理者が検索から外している資料は出典に出さない
            seen.add(d)
            filtered.append(d)
    wd = worlds.world_dir(world)  # 未登録 world は更新時刻を引かない
    stamps = documents.modified_at_map(world, filtered) if wd else {}  # 資料ごとの原本の更新時刻（資料フォルダ全体の取り込み時刻ではない）
    out = [_src_url(d, world, stamps.get(d)) for d in filtered]
    for src in out:
        note = rules.outside_note(src["doc_id"], scope_paths)
        if note:
            src["note"] = note
    return out




def _resolve_scope(message, world, scope_paths, layer=None, lens_source="auto", lens_block=None,
                   web_search=False, depth_profile=None, tools=None, tools_explicit=None):
    """有効な範囲を決める（auto-scope 推定は行わない）。未選択・全体・部分選択は別の値で、`source` で復元する。
    返り値 `{world, scope_paths, source, layer, lens_source, lens_block, web_search, depth_profile, tools}`。`source`=all（全体）／explicit（`scope_paths` のフォルダだけ）／none（共有資料を見ない・個人ワークスペースだけ）。
    - `layer`（探す対象）: 省略（`None`）のときだけ `"both"` に正規化する。不正な内部値は `layer.normalize_layer` が `ValueError`（黙って丸めない）。
    - `lens_source`（調べ方の明示指定元）: `auto`｜`explicit`｜`slash`。既定 `"auto"`。
    - `lens_block`: `ChatReq.lens`（ブロックの継続設定・自動は `None`）そのもの。スラッシュは実効レンズ（`answer.lens`）だけを 1 回上書きしブロックの選択状態を変えないため、会話を開き直したときの復元は `lens_source=="slash"` なら `lens_block`、`"explicit"` なら実効レンズ、`"auto"` なら自動を使う（`web/chat/scope.js::applyConversationScope`）。
    - `web_search`（既定 False）: このチャットで Web 検索を希望したか。実際に反映されるかは `providers/codex/sandbox.py::_web_search_disabled_value` が判定する（ここでは復元用に希望値を記録するだけ）。
    - `depth_profile`: 省略（`None`）は `"standard"` に正規化（`depth_profile_mod.normalize_depth_profile`・不正値は `ValueError`）。
    - `tools`: 省略（`None`）は全 ON に正規化（`tools_pref_mod.normalize_tools_pref`・不正値は `ValueError`）。
    - `tools_explicit`（省略可）: 利用者が実際に切り替えた軸の記録（復元専用・実行には使わない）。`None` のときはキー自体を作らない。
    `layer_mod.scope_with_layer` がこの dict をコピーするため、`answer.scope` にそのまま伝わる（旧回答は `"auto"`／`None`／`False`／`"standard"`／全 ON 扱い）。
    """
    explicit = scope.normalize_scope_paths(scope_paths)  # `ALL`（全体）・フォルダの list（部分選択）・空 list（未選択）
    sm = {"world": world, "scope_paths": [] if scope_sel.is_all(explicit) else explicit,
          "source": scope_sel.source_of(explicit),
          "layer": layer_mod.normalize_layer(layer), "lens_source": lens_source,
          "lens_block": lens_block, "web_search": bool(web_search),
          "depth_profile": depth_profile_mod.normalize_depth_profile(depth_profile),
          "tools": tools_pref_mod.normalize_tools_pref(tools)}
    if tools_explicit is not None:
        sm["tools_explicit"] = sorted({k for k in tools_explicit
                                      if k in tools_pref_mod.TOOLS_PREF_KEYS})
    return sm




def _pop_evidence_committed(env: dict, trace_nodes: dict):
    """`env["_evidence_committed"]`（provider が `_result` へ同梱したサイドカー・`providers/base.py::_evidence_committed_node`）を取り出し、`trace_nodes` へ折り込む。
    `_result` を処理（永続化）するのと同じ呼び出しの中でしか呼ばない（独立イベントにすると停止のタイミング次第で孤児になる）。公開 `answer` には残さず、無ければ `None`。
    """
    node = env.pop("_evidence_committed", None)
    if node is not None and node.get("id"):
        trace_nodes[node["id"]] = node
    return node




# 影響分析の Neo4j 安全弁（timeout＋緊急天井）に当たったときは fail-loud（偽陰性防止）: impact 経路が `GraphQueryOverloadError` を送出したら、LLM 合成を経由させず固定文言の `_result` に差し替える。この例外は impact 以外では発生しない。
def _impact_overload_result(message: str, world: str, scope_meta: dict | None) -> dict:
    """固定文言のエンベロープ（LLM 合成なし）。空/部分結果を LLM に渡すと「確実な波及は無い」という偽陰性の文言を生成しうるため、ここで完結させる。正常系と同じ `_result` 形で返す。"""
    return _fixed_lens_result("impact", GRAPH_OVERLOAD_USER_MESSAGE, "Neo4j 安全弁（timeout/緊急天井）",
                              message, world, scope_meta)


# `GraphSchemaEraError` も同じ理由で LLM 合成を経由させず固定文言で終端する。発生元は impact に限らない（troubleshoot の `lens_service.neo4j_related`・agentic `graph_neighbors` 経由もある）ため、`GraphSchemaEraError.lens` でエンベロープの lens を決める（不明は "impact"）。
def _fixed_lens_result(lens: str, headline: str, reason: str, message: str, world: str,
                       scope_meta: dict | None) -> dict:
    """固定文言のエンベロープ（LLM 合成なし・lens 汎化版）。`_impact_overload_result`/`_degrade_overload` が共有する。"""
    sm = layer_mod.scope_with_layer(scope_meta, world=world, lens=lens)
    env = {"lens": lens, "headline": headline, "summary": {"total": 0},
           "data": {}, "sources": [], "scope": sm,
           "agentic_failure": "error",  # 固定文言の縮退＝終了理由の分布で完了扱いにしない
           "route": {"lens": lens, "reason": reason, "path": chat_finalize._ROUTE_PATH.get(lens, [])}}
    decision = {"lens": lens, "input": message, "reason": reason}
    return {"env": env, "decision": decision}


def _degrade_overload(gen, message: str, world: str, scope_meta: dict | None):
    """provider.run() のイテレーション中に `GraphQueryOverloadError`／`GraphSchemaEraError` が飛んだら、固定文言の `_result` イベントへ差し替えて終端する（stream_message のラッパー）。
    `GraphSchemaEraError` は調査結果が届いた後の保険で、通常は検知時点で調査を止めない（`agentic_search.run_tool` の `graph_neighbors` 分岐と Codex の MCP 経路は機械可読コードのツール結果へ変換する）。
    """
    try:
        yield from gen
    except GraphQueryOverloadError as e:
        _log.warning("impact 経路が Neo4j 安全弁で縮退（fail-loud・reason=%s・world=%s）", e.reason, world)
        result = _impact_overload_result(message, world, scope_meta)
        yield {"type": "_result", **result}
    except GraphSchemaEraError as e:
        lens = e.lens or "impact"
        _log.warning("グラフ読み取りがスキーマ世代不一致で縮退（fail-loud・lens=%s・world=%s・stored=%s）",
                    lens, world, e.stored_era)
        result = _fixed_lens_result(
            lens, GRAPH_SCHEMA_ERA_USER_MESSAGE, "グラフのスキーマ世代不一致（今すぐ更新で解消）",
            message, world, scope_meta)
        yield {"type": "_result", **result}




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


def _prepare_turn_settings(user_id, settings, sys_settings, web_search, tools_availability, personal_only):
    """受付段階のスナップショット（settings／sys_settings／tools_availability）を使い、省略されたものだけここで読む。実行に使う `codex_web_search` はこのチャットの希望で上書きする（ローカル複製のみ・DB へは書き戻さない）。"""
    settings = settings if settings is not None else store.get_settings(user_id)
    settings = {**settings, "codex_web_search": bool(web_search)}
    # `get_provider` と同じ fresh snapshot を使う。読み取り失敗は例外として伝播し、このターンを fail-closed にする。
    sys_settings = sys_settings if sys_settings is not None else store._read_system_settings_fresh()
    if tools_availability is None:
        tools_availability = None if personal_only else agentic_search.tool_availability()
    return settings, sys_settings, tools_availability


def _select_provider(provider, settings, sys_settings):
    """呼び出し元が組み立てた Provider を優先する。無ければ設定から Codex の頭脳を作る（回答は Codex だけ）。"""
    if provider is None:
        provider = get_provider(settings, system_settings=sys_settings)
    return provider


TARGET_MISMATCH_MESSAGE = "送り先を確かめられなかったため、この質問は送っていません。もう一度送ってください。"


def _plan_send(user_id, settings, sys_settings, provider, *, web_search, tools_availability, personal_only):
    """このターンの送り先を決める。外部への送信の確認（止める・Ollama に差し替える）を済ませてから頭脳を作り、
    頭脳の実際の送り先が決めた印と違えば送らずに止める。返り値の `held` は止めるときの文（通すなら None）。
    設計: docs/design/chat.md「接続先をまたぐ会話」
    """
    settings, sys_settings, tools_availability = _prepare_turn_settings(
        user_id, settings, sys_settings, web_search, tools_availability, personal_only)
    settings, verdict = external_send_review.review_turn(settings, sys_settings, personal_only=personal_only)
    plan = {"settings": settings, "sys_settings": sys_settings, "tools_availability": tools_availability,
            "target": send_target.current(settings, sys_settings), "provider": None, "held": None}
    if verdict == external_send_review.HOLD:
        plan["held"] = external_send_review.HELD_MESSAGE
        return plan
    # 守ること: Ollama に差し替えた質問は、渡された頭脳を使わず、差し替えた設定から作り直す。
    plan["provider"] = _select_provider(None if verdict == external_send_review.LOCAL else provider,
                                        settings, sys_settings)
    actual = send_target.of_provider(plan["provider"])
    if actual is not None and actual != plan["target"]:
        plan["held"] = TARGET_MISMATCH_MESSAGE
    return plan


def _build_turn_ctx(message, world, *, user_id, personal_only, personal, users_dir, stop_event,
                    scope_meta, known, settings, explicit_lens, doc_focus, history, conversation_id,
                    codex_session_id, codex_usage_prev_total, tools_availability, t0, presearch=True):
    """provider に渡す `Ctx` と個人ファイルのヒットを用意する。個人ファイルの grep は共有資料も見るターンで個人ファイル参照 ON かつ `presearch`（頭脳が個人ファイルの道具を持たない）のときだけで、
    本人 uid の workspace 配下のみ（ES/Neo4j には書かない）。道具を持つ頭脳は回答前に探さず、頭脳が名前の一覧と道具で探して読む（個人ワークスペースだけのターンは道具を持つ Codex だけが読む）。"""
    personal_hits: list[dict] = []
    if personal and not personal_only and presearch:
        personal_hits = _personal_grep_hits(user_id, message, users_dir)
    focus = bool(doc_focus) and explicit_lens == "investigate"
    ctx = Ctx(
        message=message, world=world, pace=emit_pace(), personal_only=personal_only,
        route=_build_router(known, settings, can_ask=not personal_only,
                            explicit_lens=explicit_lens, scope_meta=scope_meta, doc_focus=focus),  # ストリーミング＝曖昧なら clarify で確認
        scope_meta=scope_meta,
        make_sources=(None if personal_only else (lambda docs: _sources(docs, world, scope_sel.from_meta(scope_meta)))),
        uid=user_id,
        personal_facts=_personal_facts(personal_hits, message) if personal_hits else "",
        personal=bool(personal),
        stop_event=stop_event,
        # 直前ターンの (user, assistant) 対（message には混ぜない・別チャネル）。conversation_id/codex_session_id は CodexProvider の resume 判定に使う。
        history=history, conversation_id=conversation_id, codex_session_id=codex_session_id,
        codex_usage_prev_total=codex_usage_prev_total,
        tools_availability=tools_availability,
        turn_started_mono=t0,  # activity.phases_ms.prepare の起点
        doc_focus=focus,
    )
    return ctx, personal_hits


def _persist_result(ev, *, ctx, message, conversation_id, user_id, settings, world, scope_meta, user_msg,
                    personal, personal_hits, explicit_lens, trace_nodes, recovered_result, t0, sent_to=None):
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
    investigation_record = ev.get("investigation_record")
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
        plan = _plan_send(user_id, settings, sys_settings, provider, web_search=web_search,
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


def stream_message(session, message, world="v1",
                   conversation_id=None, user_id="admin", scope_paths=None, layer=None, lens=None,
                   personal=False, users_dir="data/users", stop_event=None,
                   on_user_saved=None, web_search=False, depth_profile=None, tools=None,
                   tools_explicit=None, tools_availability=None, provider=None, settings=None,
                   sys_settings=None, recovered_result=None, doc_focus=False):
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
    explicit_lens, lens_source, lens_block, message = _resolve_lens(lens, message)
    conversation_id = _ensure_conversation(conversation_id, message, world, user_id)
    personal_only = scope_sel.is_none(scope_paths)  # 共有資料を見ない（個人ワークスペースだけ・Web 検索と Neo4j も使わない）
    web_search = bool(web_search) and not personal_only
    turn = _open_turn(conversation_id, user_id=user_id, settings=settings, sys_settings=sys_settings,
                      provider=provider, web_search=web_search, tools_availability=tools_availability,
                      personal=personal, personal_only=personal_only)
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
                                  sent_to=turn["target"] or send_target.UNSENT, drop_session=turn["drop_session"])
    if on_user_saved is not None:
        on_user_saved(_user_msg["id"], personal)
    # フロントの階層描画は trace_version=2 のターンにだけ適用する。`env["trace_version"]` は `_result` 到達時にしか分からないため先頭で 1 回マーカーを流す。
    # 出来事の列（`store.chat_events`）は先頭イベントを位置だけで保護するため、このマーカーは件数/バイト上限で間引かれない。会話作成・質問保存の後に出す（この境界を変えない）。
    yield {"type": "trace_meta", "trace_version": 2}
    known = [] if personal_only else _known_terms(session, world)
    scope_meta = _resolve_scope(message, world, scope_paths, layer, lens_source, lens_block, web_search,
                                depth_profile, tools, tools_explicit)
    _provider = turn["provider"]
    ctx, personal_hits = _build_turn_ctx(
        message, world, user_id=user_id, personal_only=personal_only, personal=personal, users_dir=users_dir,
        stop_event=stop_event, scope_meta=scope_meta, known=known, settings=settings, explicit_lens=explicit_lens,
        doc_focus=doc_focus, history=history, conversation_id=conversation_id, codex_session_id=codex_session_id,
        codex_usage_prev_total=codex_usage_prev_total, tools_availability=tools_availability, t0=_t0,
        presearch=not getattr(_provider, "uses_personal_tools", lambda: False)())
    # 「思考の流れ」を `messages.trace` に保存する。node は id 単位で更新され得るため id で dedup し、最終状態のみ保持する。question は別カードで表示するため含めない。
    trace_nodes, _stopped_pending = {}, False  # `_stopped_pending`: 停止を検知したが停止終端（未完了回答）をまだ受け取っていない状態
    for ev in _degrade_overload(_provider.run(ctx), message, world, scope_meta):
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
                trace_nodes=trace_nodes, recovered_result=recovered_result, t0=_t0, sent_to=turn["target"])
            # 永続化（`store.add_message`）が成功した後にだけライブ配信する（保存が確定してから画面に見せる）。
            if committed_node is not None:
                yield committed_node
            yield {"type": "answer", "conversation_id": conversation_id, "message": msg}
        elif ev["type"] == "question":
            # 確認カードを assistant メッセージとして永続化する。
            _save_clarify_message(conversation_id, user_id, settings, message, trace_nodes,
                                  ev, _user_msg["id"], personal, world, scope_meta, _t0)
            yield {**ev, "conversation_id": conversation_id, "original_message": message}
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
