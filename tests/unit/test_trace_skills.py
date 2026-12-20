"""会話トレースが一覧・操作・同じターンのMCPを区別し、個人の名前を出さない。"""
import json
from datetime import UTC, datetime

from scripts.reports import conversation_trace as trace


def test_skill_trace_counts_completed_commands_once_and_hides_unknown_names(tmp_path):
    now = datetime(2026, 10, 1, tzinfo=UTC)
    thread = trace.Thread(tmp_path, "t", None, False)

    def event(kind, **payload):
        thread.events.append((now.timestamp(), {"type": kind, "payload": payload}))

    body = "- `r0` = `/private/example/.agents/skills`\n- docx: (file: r0/docx/SKILL.md)\n" \
           "- xlsx: (file: r0/xlsx/SKILL.md)\n- hidden: (file: r0/hidden/SKILL.md)"
    event("world_state", state={"host_skills": {"body": body, "includeInstructions": True}})
    cmd = "cat .agents/skills/docx/SKILL.md .agents/skills/xlsx/example.md"
    event("response_item", type="custom_tool_call", name="exec", call_id="c",
          input=f'await tools.exec_command({{"cmd":"{cmd}"}})')
    for command, code in [(cmd, 0), ("python .agents/skills/xlsx/scripts/ledger.py", 1),
                          ("echo .agents/skills/docx/example.md", 0), ("cat .agents/skills/hidden/SKILL.md", 0)]:
        event("event_msg", type="item_completed", item={"type": "CommandExecution",
              "command": ["sh", "-lc", command], "exit_code": code})
    event("response_item", type="function_call", name="exec_command", call_id="i",
          arguments=json.dumps({"cmd": "cat .agents/skill-index.md"}))
    event("response_item", type="function_call", namespace="mcp__sherpa", name="read_doc", call_id="m")
    event("event_msg", type="mcp_tool_call_end", call_id="m", invocation={"tool": "read_doc"}, result={"Err": {}})
    turn = {"user": {"id": 1, "created_at": now}, "assistant": {"id": 2, "created_at": now, "answer": {}},
            "audit": None}
    data = {"id": 1}
    masker = trace.Masker(mask=False, salt=b"s" * 16)
    row = trace.turn_row(1, turn, data, masker, [thread])
    skills = row["skills"]
    assert skills["listed"] == ["docx", "xlsx"]
    assert skills["combined"] == ["docx", "xlsx"]
    assert skills["mcp_calls"] == skills["mcp_errors"] == 1
    assert skills["operations"] == [
        {"skill": "docx", "action": "read", "file": "SKILL.md", "status": "ok"},
        {"skill": "xlsx", "action": "read", "file": "example.md", "status": "ok"},
        {"skill": "xlsx", "action": "run", "file": "scripts/ledger.py", "status": "error"},
        {"action": "index", "status": "unknown"}]
    text = "\n".join(trace.render_turn(1, turn, data, [thread], masker))
    assert "[スキル]" in text and "scripts/ledger.py" in text and "索引の参照  終了不明" in text
    assert "hidden" not in text + json.dumps(skills)


def test_batch_read_requires_returned_body(tmp_path):
    from scripts.reports import trace_skills
    th = trace.Thread(tmp_path, "t", None, False)
    body = (trace_skills._BASE / "docx/SKILL.md").read_text(encoding="utf-8")
    for kind, content in [
        ("custom_tool_call", {"input": "cat .agents/skills/{docx,xlsx}/SKILL.md; python -V"}),
        ("custom_tool_call_output", {"output": [{"text": body + "\n---\nname: xlsx\n"}]}),
    ]:
        th.events.append((1, {"type": "response_item", "payload": {"type": kind, "call_id": "a", **content}}))
    skills = trace_skills.facts([th], [], 0, 2)["skills"]
    assert skills["operations"] == []
    assert skills["returned"] == ["docx"]
    cmd = "cat .agents/skills/docx/SKILL.md missing"
    th.events[0][1]["payload"]["input"] = json.dumps({"cmd": cmd})
    th.events.append((1, {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "command": ["sh", "-lc", cmd], "exit_code": 1}}}))
    row = trace_skills.facts([th], trace.collect_calls([th], 0, 2), 0, 2)
    assert [op["status"] for op in row["skills"]["operations"]] == ["error"]
    assert row["skills"]["returned"] == ["docx"]
    assert "成功" not in "\n".join(trace_skills.lines(row))


def test_local_batch_read_matches_only_paired_index_and_deployed_body(tmp_path):
    from scripts.reports import trace_skills
    from sherpa import codex_skills

    codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=True, authoring_skills=False)
    index = (tmp_path / ".agents/skill-index.md").read_text(encoding="utf-8")
    body = (tmp_path / ".agents/skills/investigate-spec/SKILL.md").read_text(encoding="utf-8")
    cmd = ('cat .agents/skill-index.md 2>/dev/null; echo "---"; '
           'cat .agents/skills/investigate-spec/SKILL.md 2>/dev/null | head -80')
    th = trace.Thread(tmp_path, "t", None, False)

    def event(kind, cid, **payload):
        th.events.append((1, {"type": "response_item", "payload": {"type": kind, "call_id": cid, **payload}}))

    def facts():
        return trace_skills.facts([th], trace.collect_calls([th], 0, 2), 0, 2)

    args = json.dumps({"cmd": cmd})
    output = "Output:\n" + index + "---\n" + body + "\nprivate-note"
    event("function_call", "a", name="exec_command", arguments=args)
    event("function_call_output", "b", output=output)
    event("custom_tool_call_output", "a", output=output)
    event("function_call", "c", name="read_doc", arguments=args)
    event("function_call_output", "c", output=output)
    event("function_call", "d", name="exec_command", arguments=args)
    partial = index.splitlines()[0] + "\n- investigate-spec — private-note\n" + body[:200]
    event("function_call_output", "d", output=partial)
    assert facts() == {}

    event("function_call_output", "a", output=output)
    row = facts()
    assert row["skills"]["returned"] == ["investigate-spec"]
    assert row["skills"]["index_returned"] is True
    assert row["skills"]["operations"] == [] and "listed" not in row["skills"]
    text = "\n".join(trace_skills.lines(row))
    assert "索引" in text and "成功" not in text
    assert "private-note" not in text + json.dumps(row)

    th.events[-1][1]["payload"]["output"] = index
    skills = facts()["skills"]
    assert skills["index_returned"] is True and "returned" not in skills


def test_json_wrapped_command_result_looks_at_output_only(tmp_path):
    from scripts.reports import trace_skills
    from sherpa import codex_skills

    codex_skills.deploy_skills(tmp_path, "u1", tmp_path / "users", ollama=True, authoring_skills=False)
    index = (tmp_path / ".agents/skill-index.md").read_text(encoding="utf-8")
    body = (tmp_path / ".agents/skills/investigate-spec/SKILL.md").read_text(encoding="utf-8")
    th = trace.Thread(tmp_path, "t", None, False)
    cmd = "cat .agents/skill-index.md; cat .agents/skills/investigate-spec/SKILL.md"
    for kind, data in [("custom_tool_call", {"input": json.dumps({"cmd": cmd})}),
                       ("custom_tool_call_output", {"output": [{"text": json.dumps(
                           {"exit_code": 0, "output": index + body, "notes": "private-note"})}]})]:
        th.events.append((1, {"type": "response_item", "payload": {"type": kind, "call_id": "a", **data}}))
    result = trace_skills.facts([th], [], 0, 2)
    assert result["skills"]["returned"] == ["investigate-spec"] and result["skills"]["index_returned"]
    th.events[-1][1]["payload"]["output"] = json.dumps({"exit_code": 0, "output": "", "notes": index + body})
    assert trace_skills.facts([th], [], 0, 2) == {}
