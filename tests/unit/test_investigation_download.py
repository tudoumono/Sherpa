"""回答単位の調査記録の Markdown（DB 不要）。"""
from __future__ import annotations

from sherpa import investigation_download, path_rules


def test_turn_markdown_exports_all_sources_and_only_public_execution_fields():
    rows = [{"path": f"a/{i}.md", "group": "回答の根拠", "positions": [f"{i} 行"], "reason": ""}
            for i in range(1, 101)]
    rows += [{"path": "a/hidden.md", "group": "検索で見つかっただけ"},
             {"path": "b/other.md", "group": "その他の参考資料"}]
    answer = {"scope": {"source": "explicit", "scope_paths": ["a"], "web_search": False},
              "method": {"label": "調査用", "model": "model-a"}, "lens": "investigate",
              "usage": {"input_tokens": 15, "cached_input_tokens": 0},
              "activity": {"app_version": "1.2.3", "agents": [{"compactions": [{}]}]},
              "created_files": [{"name": "成果.md", "download_url": "private_url"}],
              "sources": [{"doc_id": "a/100.md", "modified_at": "2025-01-01"}]}
    turn = {"conversation_id": 5, "id": 9, "title": "会話名", "question": "質問全文 Authorization: Bearer example-value",
            "content": "回答全文", "answer": answer, "trace": [
                {"kind": "think", "label": "考える", "detail": "private_thought"},
                {"kind": "tool", "label": "資料を検索", "status": "done"}]}
    record = {"detail": {"ledger": "plan", "plan": "調査内容", "calls": {
        "route": [{"tool": "read_doc", "exception_code": "read_timeout", "detail_dropped": True,
                   "docs": [{"doc": "a/hidden.md"}]}]}}}
    rules = path_rules.Rules([path_rules.Rule("a/hidden.md", "exclude")])
    md = investigation_download.turn_markdown(record, turn, rows, rules)
    for value in ("質問全文", "回答全文", "調査用", "model-a", "成果.md", "1.2.3", "キャッシュ入力: 0",
                  "コンテキスト圧縮回数: 1", "資料を検索", "調査内容", "read_doc", "read_timeout", "詳細を省略", "2025-01-01", "100 行"):
        assert value in md
    assert all(f"a/{i}.md" in md for i in range(1, 101))
    for value in ("private_url", "private_thought", "example-value", "hidden.md", "other.md"):
        assert value not in md


def test_no_cli_table_credentials_or_hidden_hit_metadata():
    record = {"detail": {"calls": {"found": [{"doc": "blocked/a.py", "line": 778899}],
                                   "route": [{"tool": "read_doc", "query": "hidden-query",
                                              "docs": [{"doc": "blocked/a.py", "range": "internal-range"}]}]}}}
    turn = {"answer": {}, "content": "| password | table-value |", "question": "client --password cli-value"}
    rules = path_rules.Rules([path_rules.Rule("blocked/a.py", "exclude")])
    text = investigation_download.turn_markdown(record, turn, [], rules)
    assert not any(key in text for key in ["table-value", "cli-value", "778899", "hidden-query", "internal-range"])


def test_table_password_column_and_unknown_read_in_restricted_folder():
    turn = {"answer":{"scope":{"source":"explicit","scope_paths":["a"]}},
            "content":"| user | password |\n| --- | --- |\n| demo | example-value |"}
    rows = [{"anonymous":True,"path":"資料を特定できません","group":"読み取れなかった資料","reason":"読み取り失敗"}]
    md = investigation_download.turn_markdown({}, turn, rows, path_rules.EMPTY)
    assert "example-value" not in md and "読み取り失敗" in md


def test_secret_table_with_leading_empty_cells():
    md = investigation_download.turn_markdown({}, {
        "answer": {}, "question": "|user|password|note|\n|---|---|---|\n||example-value|memo|\n"
    }, [], path_rules.EMPTY)
    assert "example-value" not in md and "[REDACTED]" in md
