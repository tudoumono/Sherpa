"""トークン使用量の集計と、MCP の予算 env、env の整数解析。
設計: docs/design/codex.md「1ターンの流れ」
"""
from __future__ import annotations

from ... import agentic_search, metering
from ... import depth_profile as depth_profile_mod
from ..base import _usage_meta


# Codex 経路の 1 件あたりのツール結果の上限（バイト）。管理画面の基準値と min() で結ぶ（256KiB 級を渡すと文脈枠を使い切るため 64KiB に固定）。
_CODEX_MCP_TOOL_BUDGET_CEILING_BYTES = 64 * 1024
# 原本読取ツール（xlsx_sheets／xlsx_range／docx_paragraphs／pptx_slides／pdf_pages）の応答 1 件の上限（バイト）。
# Codex CLI はモデルへ返す出力が約 40,000 バイトを超えると中央を落とすため、打ち切りの印（truncated 等）が消えない大きさに収める。
_CODEX_MCP_READER_BUDGET_BYTES = 30_000
# 検索ツール（ripgrep_search／es_search）の応答 1 件の上限（バイト）。ヒットの前後が消えないよう CLI の上限（約 40,000 バイト）に余裕を持たせる。
_CODEX_MCP_SEARCH_BUDGET_BYTES = 36_000
# Codex(Ollama) の構成での道具の応答 1 件の上限（バイト・全部の道具）。
# 守ること: Codex はこの構成でモデルへ返す道具の結果が約 12,000 バイトを超えると中央を落とすので、それより小さく置く。
_CODEX_OLLAMA_MCP_BUDGET_BYTES = 11_000


def _resolve_mcp_budget(system_settings: dict | None, depth_profile: str | None = None, *,
                        ollama: bool = False) -> dict[str, str]:
    """MCP 子プロセスへ渡す `SHERPA_MCP_TOOL_BUDGET_BYTES`／`SHERPA_MCP_READER_BUDGET_BYTES`（原本読取ツール用）／`SHERPA_MCP_SEARCH_BUDGET_BYTES`（検索ツール用）／`_MAX_HITS`/`_WINDOW_CAP` を1回だけ解決する。
    1件あたりのバイト予算は `agentic_search.effective_tool_result_max_bytes` の実効値と `_CODEX_MCP_TOOL_BUDGET_CEILING_BYTES`（`ollama` のときは `_CODEX_OLLAMA_MCP_BUDGET_BYTES`）の min()。累計のバイト予算は持たない。
    hits/window は API 経路と同じ `depth_profile.scaled_ratio(depth_profile.effective_base(...), profile, abs_max=...)` で深さ連動込みの実効値を解決する。`depth_profile` は `ctx.scope_meta.get("depth_profile")` の値（`None`＝標準）。
    ツール呼び出し回数の上限は渡さない。
    """
    sysset = system_settings
    if sysset is None:
        try:
            from ... import store as _store
            sysset = _store.get_system_settings()
        except Exception:
            sysset = {}
    per_result = agentic_search.effective_tool_result_max_bytes(sysset)
    per_result = min(per_result, _CODEX_OLLAMA_MCP_BUDGET_BYTES if ollama else _CODEX_MCP_TOOL_BUDGET_CEILING_BYTES)
    max_hits = depth_profile_mod.scaled_ratio(
        depth_profile_mod.effective_base(sysset, "grep_max_hits", agentic_search.MAX_HITS),
        depth_profile, abs_max=agentic_search.MAX_HITS_ABS_MAX)
    window_cap = depth_profile_mod.scaled_ratio(
        depth_profile_mod.effective_base(sysset, "read_window", agentic_search.READ_WINDOW),
        depth_profile, abs_max=agentic_search.READ_WINDOW_ABS_MAX)
    return {
        "SHERPA_MCP_TOOL_BUDGET_BYTES": str(per_result),
        "SHERPA_MCP_READER_BUDGET_BYTES": str(min(per_result, _CODEX_MCP_READER_BUDGET_BYTES)),
        "SHERPA_MCP_SEARCH_BUDGET_BYTES": str(min(per_result, _CODEX_MCP_SEARCH_BUDGET_BYTES)),
        "SHERPA_MCP_TOOL_MAX_HITS": str(max_hits),
        "SHERPA_MCP_TOOL_WINDOW_CAP": str(window_cap),
    }


def _usage_from_turn_completed(event: dict, model: str | None, *, codex_model_provider: str | None = None,
                               system_settings: dict | None = None) -> dict | None:
    """`codex exec --json` の `turn.completed` イベントから usage を取り出す。usage が無い/型不正なら None。
    `codex_model_provider`/`system_settings`: 呼び出し元が `"ollama"`/`"openai"` と設定スナップショットを渡し、`agent_constructs.is_local` の4値判定へ委ねる（Codex は常に `provider_id="codex"` を名乗るため実際の接続先はここでしか分からない）。
    """
    if not isinstance(event, dict) or event.get("type") != "turn.completed":
        return None
    u = event.get("usage")
    if not isinstance(u, dict):
        return None
    from ... import agent_constructs
    return _usage_meta("codex", model,
                       input_tokens=u.get("input_tokens"),
                       cached_input_tokens=u.get("cached_input_tokens"),
                       output_tokens=u.get("output_tokens"),
                       reasoning_output_tokens=u.get("reasoning_output_tokens"),
                       cache_write_tokens=metering.cache_write_from_usage(u, u.get("input_tokens_details")),
                       is_local=agent_constructs.is_local("codex", codex_model_provider=codex_model_provider,
                                                          system_settings=system_settings))


def _accumulate_codex_usage(prev: dict | None, new: dict | None) -> dict | None:
    """自動継続で attempt をまたいだときの usage は最新の snapshot を採用する（足し合わせない）。`turn.completed.usage` はセッション累計で、継続 attempt の値は前 attempt の分を含むため。`None` の attempt は無視する。"""
    return prev if new is None else new


# 4 種とは別に持つキャッシュ書き込み量の欄（返されなければ None＝不明）。
CACHE_WRITE_KEY = "cache_write_tokens"
