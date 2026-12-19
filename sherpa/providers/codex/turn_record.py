"""調査記録・検索回数・制限とターンの付加情報をまとめる。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

import re
from pathlib import Path

from ... import agentic_search, tool_call_log
from ...investigation_record_render import describe_dropped
from ...store.investigation_records import trim_calls
from .call_log import call_record_sections
from .codex_cli import apply_codex_usage
from .mcp import _apply_codex_neighbors
from . import plan_ledger


# 「使った検索」に数える道具（原本の読み取りと一覧は数えない）。
_SEARCH_TOOL_NAMES = frozenset({"ripgrep_search", "es_search", "glob_search", "graph_neighbors",
                                "graph_resolve", "graph_impact"})


def _count_searches(activity) -> int:
    """利用統計の活動記録（親と子の全エージェント）から、検索の道具の呼出し回数を数える。取れなければ 0。"""
    total = 0
    for agent in (activity or {}).get("agents") or [] if isinstance(activity, dict) else []:
        tools = agent.get("tools") if isinstance(agent, dict) else None
        for name, stats in (tools.items() if isinstance(tools, dict) else []):
            calls = stats.get("calls") if isinstance(stats, dict) else None
            if (isinstance(name, str) and name.split("__")[-1] in _SEARCH_TOOL_NAMES
                    and isinstance(calls, int) and not isinstance(calls, bool)):
                total += calls
    return total


# 全件・一覧・影響範囲を求める依頼の言い回し（検索の取りこぼしが答えに効く依頼）。
_EXHAUSTIVE_RE = re.compile(r"全件|全て|すべて|一覧|洗い出|網羅|漏れなく|影響範囲|影響先|どこで使")


def _is_exhaustive_request(message, lens) -> bool:
    """全件・一覧・影響範囲を求める依頼か（影響のレンズ、または依頼文の言い回しで判定する）。"""
    return lens == "impact" or bool(_EXHAUSTIVE_RE.search(message or ""))


# 調査の記録に入れる調査計画書の上限（文字数）。超えた分は切って印を付ける。
_RECORD_PLAN_MAX_CHARS = 400_000


def _count_search_calls(st) -> int | None:
    """Sherpa が取った道具の呼び出しの記録（`st.call_log`）から検索の道具の回数を数える。記録が無ければ None。"""
    merged = st.call_log
    if merged is None or not merged.rows:
        return None
    return sum(1 for r in merged.rows if str(r.get("tool") or "").split("__")[-1] in _SEARCH_TOOL_NAMES)


def _finish_record(st, env) -> None:
    """調査の記録に、計画書の方式なら調査計画書の全文を、どの方式でも道具の打ち切りと調べた量を足す（回答には出さない分）。"""
    plan = st._plan_final if st._ledger_style != "json" else None
    payload = st._investigation_record_payload
    if payload is None and plan is None:
        return
    if payload is None:
        payload = {"complete": False, "manifest": None, "items": {}, "coverage": {}, "reviews": [],
                   "coverage_detail": {}, "extras": {"ledger": "none"}}
        st._investigation_record_payload = payload
    extras = payload.setdefault("extras", {})
    if plan is not None:
        extras["ledger"] = "plan"
        extras["plan"] = plan.text[:_RECORD_PLAN_MAX_CHARS]
        if len(plan.text) > _RECORD_PLAN_MAX_CHARS:
            extras["plan_truncated"] = True
    limits = {k: v for k, v in (env.get("limits") or {}).items() if v}
    if limits:
        extras["limits"] = limits
    effort = (env.get("investigation") or {}).get("effort")
    if effort:
        extras["effort"] = effort
    from ... import investigation_summary
    lines = investigation_summary.record_lines(limits, effort)
    if lines:
        extras["record_lines"] = lines
    if not isinstance(env.get("investigation"), dict):
        env["investigation"] = {"ledger": extras.get("ledger", "none")}


def _record_calls_only(st, env):
    """台帳が無いターンでも、道具の記録があれば調べた経路・見つかった資料だけを調査の記録に残す。"""
    # 台帳が無いターンも、道具の記録があれば調べた経路・見つかった資料だけを調査の記録に残す（台帳の判定・注記・統計には載せない）。
    _calls_only = call_record_sections(st)
    if _calls_only is not None:
        _rec_calls, _rec_dropped = trim_calls(None, {}, {}, [], {}, _calls_only)
        _extras = {"ledger": "none", "calls": _rec_calls}
        if st.call_log is not None and st.call_log.missing:
            _extras["call_log_missing"] = st.call_log.missing
        if _rec_dropped:
            _extras["dropped"] = _rec_dropped
            st._record_notes.append(describe_dropped(_rec_dropped))
        env["investigation"] = {"ledger": "none"}  # 調査の記録のダウンロード導線の印（`recorded`）の置き場
        st._investigation_record_payload = {
            "complete": False, "manifest": None, "items": {}, "coverage": {}, "reviews": [],
            "coverage_detail": {}, "extras": _extras,
        }


def _plan_report(st, env) -> None:
    """計画書方式のターンで、計画書の要約を `env["investigation"]` に載せる。"""
    if st._ledger_style != "json" and st._investigation_dir is not None:
        env["investigation"] = {**(env.get("investigation") or {}), **plan_ledger.turn_report(st)}


def _merge_limits(st, env, _mcp_error_codes):
    """自動継続の回数・グラフと全文検索の縮退・道具の打ち切りの件数を env へ合流させる（通常の仕上げと回収の経路で 1 回だけ）。"""
    if st._limits_merged:
        return
    st._limits_merged = True
    # limits（利用統計「打ち切りの内訳」）: 自動継続はこの `run()` 自身が判定しているためここで数える（`search_truncated`／`tool_result_clipped` は `mcp_server.py` が呼び出しの記録の事実で報告した値、`repeated_tool_call` はまとめた呼び出しの記録から数えた値を下で合流させる）。
    if st._auto_continue_count and isinstance(env, dict):
        env["limits"] = {**(env.get("limits") or {}), "auto_continues": st._auto_continue_count}
    # Codex の結果の印。止めたときの保存・終了理由の分け方が見る。
    if isinstance(env, dict):
        env["codex_result"] = True
    # グラフ・全文検索の縮退（親が検知した世代不一致＋子が呼び出しの記録の事実で報告した障害コード）を1つの印にまとめる。世代不一致が1件でもあれば「再取り込み待ち」を優先する。通知文言・グラフ側の計数は `chat_finalize._finalize`（`_apply_graph_degraded`）が env のこの印から組む。
    if isinstance(env, dict):
        # `env` に既に世代不一致が立っていれば、子の接続断で上書きしない（「再取り込み待ち」を優先する）。
        _era = (st._graph_schema_era_error is not None
                or agentic_search.GRAPH_REINGEST_ERROR_CODE in _mcp_error_codes
                or env.get("graph_degraded") == agentic_search.GRAPH_REINGEST_ERROR_CODE)
        if _era:
            env["graph_degraded"] = agentic_search.GRAPH_REINGEST_ERROR_CODE
        elif "graph_unavailable" in _mcp_error_codes:
            env["graph_degraded"] = "graph_unavailable"
        if any(c in _mcp_error_codes for c in ("es_unavailable", "es_query_failed")):
            env["limits"] = {**(env.get("limits") or {}), "backend_unavailable_fulltext": True}
        # MCP ツール結果のバイト予算（per-call クリップ）を利用統計「打切りの内訳」へ合流させる。
        if st._mcp_tool_result_clipped:
            env["limits"] = {**(env.get("limits") or {}),
                             "tool_result_clipped": (env.get("limits") or {}).get(
                                 "tool_result_clipped", 0) + st._mcp_tool_result_clipped}
        # 同じ道具を同じ引数でもう一度呼んだ回数（まとめた呼び出しの記録の `repeat` から数える）。
        repeated = tool_call_log.repeated_calls(st.call_log) if st.call_log is not None else 0
        if repeated:
            env["limits"] = {**(env.get("limits") or {}), "repeated_tool_call": repeated}
        # `run_tool()` 自身の内部切り詰め（grep ヒット上限・件数上限等）も同じ経路で合流させる（API 経路の `_record_run_tool_limits` と同じ語彙 `search_truncated`）。
        if st._mcp_search_truncated:
            env["limits"] = {**(env.get("limits") or {}),
                             "search_truncated": (env.get("limits") or {}).get(
                                 "search_truncated", 0) + st._mcp_search_truncated}
        # MCP ツール呼び出し回数の上限到達も同じ経路で合流させる（`total_budget_hit` と同じ bool 方式）。
        if st._mcp_tool_calls_exhausted:
            env["limits"] = {**(env.get("limits") or {}), "tool_calls_exhausted": True}


def _apply_turn_meta(ctx, st, decision, env, mcp_neighbors, codex_created_files, _created_file_rows):
    """近傍のカード・利用量・調べた量・セッション id・作成したファイルを env へ載せる。"""
    # troubleshoot は Codex が実際に引いた近傍を UI カードにする（`_gather` 由来を Codex の実調査由来で上書きする）。
    _apply_codex_neighbors(env, mcp_neighbors, decision.get("lens") if decision else None)
    apply_codex_usage(ctx, st, env)
    # 使った検索と読んだ資料の数（取れる範囲）と、調査記録を縮めた旨を調査台帳の欄に添える（「調べた範囲」の素材）。
    if isinstance(env.get("investigation"), dict) and env["investigation"].get("ledger") != "none":
        _searches = _count_search_calls(st)
        env["investigation"]["effort"] = {"searches": _searches if _searches is not None
                                          else _count_searches(env.get("activity")),
                                          "docs_read": len(set(st._mcp_read_docs))}
        if st._record_notes:
            env["investigation"]["record_notes"] = list(st._record_notes)
        if _is_exhaustive_request(ctx.message, (decision or {}).get("lens")):
            env["investigation"]["exhaustive"] = True
    # 捕捉した session/thread id を env に載せる（chat_service が `store.set_session_id` で永続化し次ターンの resume 判定に使う）。ゲートは `_session_persistence_enabled`（conversation_id あり かつ サンドボックス有効）を使う（`SHERPA_CODEX_SANDBOX=0` は使い捨て thread_id のため DB に保存すると次回の resume が必ず失敗する）。
    if st._session_persistence_enabled and st.thread_id:
        env["codex_session_id"] = st.thread_id
    # Codex がファイルを作成した場合は env に記録する（chat_service が contains_personal を立てる）。files/ 外への書き込みも含めて codex_wrote_files フラグを立てる。
    if codex_created_files:
        env["codex_wrote_files"] = [Path(f).name for f in codex_created_files] or True
    # 台帳登録に成功したファイルを UI の「作成したファイル」カード用に env へ載せる（既存の /workspace/files DL API を再利用・rel_path は同名衝突回避後の最終名）。
    if _created_file_rows:
        env["created_files"] = [
            {"name": r["rel_path"], "download_url": f"/workspace/files/{r['id']}/download"}
            for r in _created_file_rows
        ]
