"""道具ディスパッチ。`run_tool(name, args, world, scope_paths, ...)` が読み取り部品 `parts/read/kb_tools/dispatch.run_tool` へ渡す。
個人ファイルの道具（`personal_search`・`personal_read`）だけは `parts/read/personal.run_tool` へ渡す（資料フォルダの除外規則はかけない）。

MCP・回答ループ・外部 API が共有する。
設計: docs/design/interfaces.md「MCP の道具」
"""
from __future__ import annotations

from .es import reading
from .parts.read import personal; from .parts.read.kb_tools import dispatch, hit_state


def run_tool(name: str, args: dict, world: str, scope_paths,
            deadline: float | None = None, layer=None,
            max_hits: int | None = None, window_cap: int | None = None,
            tool_result_max_bytes: int | None = None,
            graph_only: bool = False, partial_on_deadline: bool = False,
            personal_ctx=None, should_stop=None) -> tuple[dict, set, list, list]:
    """道具名で振り分けて実行する。戻り値は `(結果, 触れた doc_id 集合, 引用候補, 候補カード)`。
    `personal_ctx`: 個人ファイルの道具に渡す `personal.PersonalContext`（呼び出し側が利用者を決めて作る・無ければ個人ファイルの道具は拒む）。
    `should_stop`: 待つ道具（`pdf_page_ocr`）が待ちをやめるかを聞く関数（省略は期限まで待つ）。"""
    args = args or {}
    if name in personal.TOOL_NAMES:
        return personal.run_tool(name, args, personal_ctx, deadline=deadline, tool_result_max_bytes=tool_result_max_bytes)

    def call():
        return dispatch.run_tool(name, args, world, scope_paths, deadline=deadline, layer=layer,
                                 max_hits=max_hits, window_cap=window_cap,
                                 tool_result_max_bytes=tool_result_max_bytes, graph_only=graph_only,
                                 partial_on_deadline=partial_on_deadline, should_stop=should_stop)

    # `es_search` は、検索から親の断片の取得までを 1 つの索引へ送る
    return reading.one_index(world, call) if name == "es_search" else call()


def pop_hit_scores() -> list:
    """直前の `es_search` のヒットの点数を取り出す（結果とは別に、呼び出しの記録だけが使う）。"""
    return hit_state.pop_hit_scores()


def pop_hit_ranks() -> list:
    """直前の検索のヒットの元の順位を取り出す（結果とは別に、呼び出しの記録だけが使う）。"""
    return hit_state.pop_hit_ranks()
