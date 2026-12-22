"""読み取りの道具（KB 検索・グラフ探索・原本取得）の部品。
`dispatch.run_tool(name, args, world, scope_paths, ...)` が道具ディスパッチの正本。MCP（`mcp_server.py`）・チャットの回答ループ・簡易チャット（`/ext/v1/answer`）が `sherpa.tool_dispatch.run_tool` 経由で共有する。
権限（資料フォルダ・scope_paths・layer・personal 除外）は呼び出し側が確定済みの値を渡す契約で、この部品自身は権限を持たず、書き込みも行わない。
使う側は下位モジュールを import して属性で読む（`from sherpa.parts.read.kb_tools import dispatch`）。
設計: docs/design/interfaces.md「読み取り部品（境界としての切り出し済み・手順②）」、docs/design/codex.md「MCP の道具」
"""

__all__ = ["base", "direct_text", "dispatch", "doc_paths", "hit_state", "missing_doc", "reader_finish"]
