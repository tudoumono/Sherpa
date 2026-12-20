"""会話トレースのスキル一覧・コマンドの記録。同梱ファイル名だけを出す。"""
from __future__ import annotations

import re
import shlex
import sys
from collections import Counter
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from scripts.reports import trace_commands  # noqa: E402
from sherpa import codex_skills, tool_names  # noqa: E402

_BASE = codex_skills.BASE_SKILLS_DIR
_NAMES = {p.parent.name for p in _BASE.glob("*/SKILL.md")}
_FILES = {p.relative_to(_BASE).as_posix() for p in _BASE.glob("*/**/*")
          if p.is_file() and p.suffix in {".md", ".py", ".sh", ".js", ".css"}}
_READ = {"cat", "head", "tail", "sed", "nl", "less", "more"}
_RUN = {"python", "python3", "node", "sh", "bash"}


def _listed(state) -> set | None:
    host = state.get("host_skills") if isinstance(state, dict) else None
    body = host.get("body") if isinstance(host, dict) else None
    if not isinstance(body, str) or host.get("includeInstructions") is False:
        return None
    roots = set(re.findall(r"(?m)^- `(r\d+)` = `[^`\n]*/\.agents/skills`", body))
    return {name for root, name in re.findall(r"\(file: ([^\n]+)/([^/\n]+)/SKILL\.md\)", body)
            if name in _NAMES and (root in roots or root.endswith("/.agents/skills"))}


def _operations(command: str, code):
    if ".agents/" not in command:
        return
    try:
        words = shlex.split(command)
    except ValueError:
        return
    if not words or any(c in command for c in ";&|<>`$\n"):
        return
    program = words[0].rsplit("/", 1)[-1]
    status = "unknown" if type(code) is not int else "error" if code else "ok"
    if program in _READ:
        paths = words[1:]
    elif program in _RUN:
        if "-c" in words or "-m" in words:
            return
        paths = [next((w for w in words[1:] if not w.startswith("-")), "")]
    else:
        paths = words[:1]
    for path in paths:
        if program in _READ and (path == ".agents/skill-index.md" or path.endswith("/.agents/skill-index.md")):
            yield {"action": "index", "status": status}
            continue
        _, marker, rel = ("/" + path).rpartition("/.agents/skills/")
        if not marker or rel not in _FILES:
            continue
        name, file = rel.split("/", 1)
        if name in _NAMES and (program in _READ or file.startswith("scripts/")):
            yield {"skill": name, "action": "read" if program in _READ else "run", "file": file, "status": status}


def _completed(item):
    if not isinstance(item, dict) or item.get("type") != "CommandExecution":
        return None
    cmd = item.get("command")
    if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
        return cmd[-1] if len(cmd) == 3 and cmd[1] in ("-lc", "-c") else shlex.join(cmd)
    return cmd if isinstance(cmd, str) else None


@lru_cache(maxsize=1)
def _bundled_texts():
    texts = {}
    entries = set()
    for name in sorted(_NAMES):
        try:
            body = (_BASE / name / "SKILL.md").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            continue
        if body:
            texts[name] = {body, tool_names.qualify_tool_names(body, True)}
        entry = codex_skills.skill_index_entry(_BASE / name)
        if entry:
            entries.add(entry)
    return texts, entries


def _returned_skills(thread, start, end):
    """複合コマンドでも、同梱の本文が実際に返ったときだけ参照を補う。"""
    pending = {}
    returned = set()
    index_returned = False
    for ep, rec in thread.events:
        payload = rec.get("payload")
        if not start <= ep <= end or rec.get("type") != "response_item" or not isinstance(payload, dict):
            continue
        cid = payload.get("call_id")
        if not isinstance(cid, str) or not cid:
            continue
        kind = payload.get("type")
        if kind == "custom_tool_call" or (kind == "function_call" and payload.get("name") == "exec_command"):
            cmd = payload.get("input") if kind == "custom_tool_call" else trace_commands._exec_command(payload)
            if isinstance(cmd, str):
                targets = "SKILL.md" in cmd, ".agents/skill-index.md" in cmd
                if any(targets):
                    pending[kind + "_output", cid] = targets
            continue
        if kind not in ("custom_tool_call_output", "function_call_output") or (kind, cid) not in pending:
            continue
        read_skill, read_index = pending.pop((kind, cid))
        output = trace_commands.command_text(payload.get("output"))
        texts, entries = _bundled_texts()
        if read_index:
            index_returned |= any(line == codex_skills.INDEX_HEADER and entry in entries
                                  for line, entry in pairwise(output.splitlines()))
        if read_skill:
            for name, variants in texts.items():
                if any(body in output for body in variants):
                    returned.add(name)
    return returned, index_returned


def facts(threads, calls, start, end) -> dict:
    listed = set()
    has_list = False
    operations = []
    completed = Counter()
    returned = set()
    index_returned = False
    for thread in threads:
        names, has_index = _returned_skills(thread, start, end)
        returned.update(names)
        index_returned |= has_index
        for ep, rec in thread.events:
            payload = rec.get("payload")
            if not start <= ep <= end or not isinstance(payload, dict):
                continue
            if rec.get("type") == "world_state":
                names = _listed(payload.get("state"))
                if names is not None:
                    has_list = True
                    listed.update(names)
            if rec.get("type") == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item")
                command = _completed(item)
                if command:
                    completed[thread.tid, command] += 1
                    operations.extend(_operations(command, item.get("exit_code")))
    for call in calls:
        if not call.command:
            continue
        key = call.thread.tid, call.command
        if completed[key]:
            completed[key] -= 1
        else:
            operations.extend(_operations(call.command, call.exit_code))
    if not has_list and not operations and not returned and not index_returned:
        return {}
    mcp = [c for c in calls if c.is_mcp]
    used = sorted(returned | {op["skill"] for op in operations if "skill" in op and op["status"] == "ok"})
    skills = {"operations": operations, "combined": used if len(used) > 1 else [],
              "mcp_calls": len(mcp), "mcp_errors": sum(c.is_error for c in mcp)}
    if returned:
        skills["returned"] = sorted(returned)
    if index_returned:
        skills["index_returned"] = True
    if has_list:
        skills["listed"] = sorted(listed)
    return {"skills": skills}


def lines(facts: dict) -> list[str]:
    skills = facts.get("skills")
    if not skills:
        return []
    listed = "、".join(skills["listed"]) or "なし" if "listed" in skills else "記録なし"
    out = ["[スキル]（標準名のみ）", f"  配備先から提示された一覧  {listed}"]
    for op in skills["operations"]:
        result = {"ok": "成功", "error": "失敗", "unknown": "終了不明"}[op["status"]]
        action = {"index": "索引の参照", "read": "参照", "run": "実行"}[op["action"]]
        target = f'  {op["skill"]}/{op["file"]}' if "skill" in op else ""
        out.append(f"  {action}{target}  {result}")
    if skills.get("index_returned"):
        out.append("  返却に標準手順の索引あり（コマンドの成否とは別）")
    if skills.get("returned"):
        out.append("  返却に同梱本文あり（コマンドの成否とは別）  " + "、".join(skills["returned"]))
    if not skills["operations"]:
        out.append("  判別できた操作なし")
    if skills["combined"]:
        out.append("  同じターンで本文返却または操作成功  " + "、".join(skills["combined"]))
    out.append(f"  同じターンのMCP {skills['mcp_calls']} 回（失敗 {skills['mcp_errors']} 回）")
    out.append("  操作の成否はコマンドの終了コード。トークンはターン全体の集計で、各スキルの寄与は不明。")
    return out
