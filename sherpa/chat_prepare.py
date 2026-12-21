"""チャットの検索範囲・経路・送り先と provider に渡す文脈を組み立てる。"""
from __future__ import annotations

import logging
from urllib.parse import quote

from . import agentic_search, chat_finalize, citations, documents, scope, scope_sel, store, worlds
from . import external_send_review, send_target
from . import depth_profile as depth_profile_mod
from . import layer as layer_mod
from . import tools_pref as tools_pref_mod
from .ingest import importance
from .agents import Ctx, get_provider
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
from .chat_personal import _personal_facts, _personal_grep_hits

_log = logging.getLogger("sherpa")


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
    extension = settings.pop("_chat_extension", None)
    settings, verdict = external_send_review.review_turn(settings, sys_settings, personal_only=personal_only, user_id=user_id)
    plan = {"settings": settings, "sys_settings": sys_settings, "tools_availability": tools_availability,
            "target": send_target.current(settings, sys_settings), "provider": None, "held": None}
    if verdict == external_send_review.HOLD:
        plan["held"] = external_send_review.HELD_MESSAGE
        return plan
    # 守ること: Ollama に差し替えた質問は、渡された頭脳を使わず、差し替えた設定から作り直す。
    plan["provider"] = _select_provider(None if verdict == external_send_review.LOCAL else provider,
                                        settings, sys_settings)
    actual = send_target.of_provider(plan["provider"])
    from . import chat_methods
    if (settings or {}).get("method_id"):
        if (actual is None or actual != plan["target"] or verdict != external_send_review.PASS
                or not chat_methods.matches_provider(plan["provider"], settings, sys_settings)):
            plan["held"] = TARGET_MISMATCH_MESSAGE
        else:
            plan["target"] = "method:" + settings["method_id"]
    elif actual is not None and actual != plan["target"]:
        plan["held"] = TARGET_MISMATCH_MESSAGE
    if not plan["held"]:
        method = chat_methods.snapshot(plan["provider"], settings, sys_settings)
        if method:
            settings["method"] = method
            if not chat_methods.can_search_web(sys_settings, method["provider"]):
                settings["codex_web_search"] = False
                plan["provider"]._web_search = False
        if extension:
            from . import chat_extensions
            chat_extensions.apply(plan, extension)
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
