"""調査手順の参照と資料の調査を分ける。"""
import json

import _codex_workspace_authoring as helper
import pytest

from sherpa import agents, citation_marks, retrieval_ledger


def _turn(tmp_path, monkeypatch, command, *, list_doc=False):
    body = helper._PY + helper._emit({"type": "thread.started", "thread_id": "TH-SKILL"})
    body += f'''import json, pathlib
command = {command!r}
item = {{"id": "cmd", "type": "command_execution",
        "command": command.replace("<run>", str(pathlib.Path.cwd())) if isinstance(command, str) else command}}
print(json.dumps({{"type": "item.started", "item": dict(item, status="in_progress")}}))
print(json.dumps({{"type": "item.completed", "item": dict(item, status="completed", exit_code=0)}}))
'''
    if list_doc:
        body += helper._mcp_call("list_docs", {})
        body += helper._facts_snippet([{"attempt": 1, "tool": "list_docs", "facts": {"found": [helper._DOC]}}])
    answer = f"対象の文書です。\n\n参照した資料:\n- {helper._DOC}" if list_doc else "問題ありません。"
    body += helper._msg(json.dumps({"status": "final", "answer": answer, "next_step": None}, ensure_ascii=False))
    helper._install_codex(tmp_path, monkeypatch, body, sandbox="1")
    monkeypatch.setenv("SHERPA_USE_FIXTURES", "1")
    monkeypatch.setenv("SHERPA_CODEX_OUTPUT_SCHEMA", "1")
    local = agents.CodexProvider(model="skill-test", ollama_base_url="http://localhost:11434", system_settings={})
    ctx = helper._ctx("skill-read", helper._make_sources, "investigate", conversation_id=954)
    events = list(local.run(ctx))
    return events, helper._result_env(events)


def test_index_alone_keeps_command_trace_but_prompts_for_research_and_warns(tmp_path, monkeypatch):
    events, env = _turn(tmp_path, monkeypatch, "cat .agents/skill-index.md")
    assert [e["status"] for e in events if e.get("id") == "cx-cmd"] == ["active", "done"]
    assert env["tool_use"]["verdict"] == "unused" and env["tool_use"]["nudged"]
    assert "no_tool_use" in [n["kind"] for n in env["notices"]]


@pytest.mark.parametrize("command,expected", [
    ("cat .agents/skill-index.md", citation_marks.FOUND_ONLY),
    ("/bin/bash -lc 'cat <run>/.agents/skills/investigate-spec/SKILL.md'", citation_marks.FOUND_ONLY),
    (f"cat {helper._DOC}", citation_marks.UNKNOWN),
    (f"cat .agents/skill-index.md {helper._DOC}", citation_marks.UNKNOWN),
    (f"sh -c 'cat .agents/skill-index.md && cat {helper._DOC}'", citation_marks.UNKNOWN),
    ("cat /other/.agents/skill-index.md", citation_marks.UNKNOWN),
    ("python .agents/skills/xlsx/scripts/ledger.py", citation_marks.UNKNOWN),
    ("cat '.agents/skill-index.md", citation_marks.UNKNOWN),
    (None, citation_marks.UNKNOWN),
])
def test_listed_doc_stays_found_only_unless_shell_could_have_read_material(tmp_path, monkeypatch, command, expected):
    _, env = _turn(tmp_path, monkeypatch, command, list_doc=True)
    assert env["tool_use"]["verdict"] == "used" and not env["tool_use"]["nudged"]
    citations = env["citations"]
    assert [(m["doc"], m["state"]) for m in citations["marks"]] == [(helper._DOC, expected)]
    assert (retrieval_ledger.INCOMPLETE_SHELL in citations.get("incomplete", [])) == (expected == citation_marks.UNKNOWN)
