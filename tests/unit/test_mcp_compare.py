"""道具の呼び出しの前後比較: 数え方・同じ引数の繰り返し・片方にしか無い質問・失敗の試行を落とさないこと。"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.bench import mcp_compare

TS = "2026-12-06T00:00:00.000Z"


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _session(root: Path, conversation: int, name: str, calls: list[tuple[str, dict]]) -> None:
    """Codex のセッション記録の代役（1 スレッド 1 ファイル）。"""
    path = root / f"runtime/users/admin/workspace/.codex-sessions/{conversation}/sessions/2026/{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "session_meta", "payload": {"id": name}}]
    for i, (tool, args) in enumerate(calls):
        lines.append({"timestamp": TS, "type": "event_msg", "payload": {
            "type": "mcp_tool_call_end", "call_id": f"{name}-{i}",
            "invocation": {"server": "sherpa", "tool": tool, "arguments": args},
            "result": {"Ok": {"content": [{"type": "text", "text": "{}"}]}}}})
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")


def _trial(root: Path, key: str, cls: str, conversation: int, *, calls=None, body="回答", recall=0.5, seconds=10.0):
    target = root / "trials" / key
    _write(target / "result.json", {"classification": {"class": cls, "reason": "x"}, "conversation_id": conversation,
                                    "wall_seconds": seconds, "recall": recall, "precision": 1.0})
    if calls is not None:
        _write(target / "calls.json", calls)
    _write(target / "answer.json", {"body": body})


def _outputs(tmp_path: Path) -> tuple[Path, Path]:
    base, head = tmp_path / "base", tmp_path / "head"
    _trial(base, "plan_main/code/q1", "complete", 1, body="前の回答", calls={"v": 1, "calls": 4, "route": [
        {"tool": "es_search", "degrade_reason": "es_query_failed", "deadline": "partial"},
        {"tool": "es_search", "degrade_reason": "es_query_failed"},
        {"tool": "read_doc", "deadline": "stopped", "exception_code": "pool_failed"},
        {"tool": "read_doc"}]})
    # 同じ道具・同じ引数（キーの順だけ違う）を親で 2 回、下調べ役でもう 1 回。引数の中身の解釈はしない（空白違いは別）。
    _session(base, 1, "parent", [("mcp__sherpa__es_search", {"query": "a", "k": 5}), ("es_search", {"k": 5, "query": "a"}),
                                 ("es_search", {"query": "a ", "k": 5})])
    _session(base, 1, "child", [("es_search", {"query": "a", "k": 5}), ("read_doc", {"doc": "x"})])
    _trial(base, "plan_main/code/q2", "complete", 2, calls={"absent": "no_record"})
    _trial(head, "plan_main/code/q1", "infrastructure", 3, body="後の回答", recall=0.0, seconds=30.0, calls={
        "v": 1, "calls": 3, "route_omitted": 1, "route": [
            {"tool": "es_search", "error": "duplicate_tool_call"}, {"tool": "es_search", "outer_clipped": True},
            {"tool": "read_doc"}]})
    _trial(head, "plan_main/multihop/q3", "complete", 4, calls={"v": 1, "calls": 1, "route": [{"tool": "read_doc"}]})
    return base, head


def _row(md: str, key: str) -> list[str]:
    line = next(x for x in md.splitlines() if x.startswith(f"| {key} |"))
    return [c.strip() for c in line.strip("|").split("|")]


def test_rows_count_each_mark_and_repeats_with_sorted_keys_only(tmp_path: Path):
    base, head = _outputs(tmp_path)
    a, b = mcp_compare.collect(base), mcp_compare.collect(head)
    q1 = a["plan_main/code/q1"]
    assert (q1["calls"], q1["session_calls"], q1["repeats"]) == (4, 5, 2)
    assert (q1["deadline_partial"], q1["deadline_stopped"], q1["exceptions"]) == (1, 1, 1)
    assert q1["degrade"] == {"es_query_failed": 2} and q1["refused"] == 0
    h1 = b["plan_main/code/q1"]
    assert (h1["refused"], h1["outer_clipped"], h1["repeats"], h1["counted"]) == (1, 1, None, False)

    md = mcp_compare.compare_markdown(a, b, "base", "head")
    cols = dict(zip(["質問", "前", "後", *(h for _, h in mcp_compare.COUNT_COLUMNS), "縮退", "秒", "Recall", "Precision"],
                    _row(md, "plan_main/code/q1")))
    assert cols["前"] == "完答(a)" and cols["後"].startswith("失敗（基盤障害(c)）")
    assert cols["呼び出し"] == "4 → 3 (-1)" and cols["断り"] == "0 → 1 (+1)" and cols["外側の切り詰め"] == "0 → 1 (+1)"
    assert cols["同じ引数の再呼び出し"] == "2 → -" and cols["縮退"] == "es_query_failed:2 → 0"
    assert cols["秒"] == "10 → 30 (+20)" and cols["Recall"] == "0.500 → 0.000 (-0.500)"
    assert "経路の行に上限の省略か記録の欠けがある質問" in md and "plan_main/code/q1" in md.splitlines()[-1]


def test_questions_on_one_side_and_missing_records_are_kept_and_named(tmp_path: Path):
    base, head = _outputs(tmp_path)
    a, b = mcp_compare.collect(base), mcp_compare.collect(head)
    md = mcp_compare.compare_markdown(a, b, "base", "head")
    only_base, only_head = _row(md, "plan_main/code/q2"), _row(md, "plan_main/multihop/q3")
    assert only_base[1] == "完答(a)・記録なし(no_record)" and only_base[2] == "無い"
    assert only_head[1] == "無い" and only_head[2] == "完答(a)" and only_head[3] == "1"
    total = _row(md, "合計")
    assert total[1] == "2 問（失敗 0）" and total[2] == "2 問（失敗 1）" and total[3] == "4 → 4 (+0)"
    # Recall の平均は失敗でない試行だけ（後は q3 の 0.5 だけ）
    assert total[-2] == "0.500 → 0.500 (+0.000)"

    answers = mcp_compare.answers_markdown(a, b, "base", "head")
    q1 = answers.split("## plan_main/code/q1")[1].split("\n## ")[0]
    assert "前の回答" in q1 and "後の回答" in q1 and "### 後（失敗（基盤障害(c)））" in q1
    assert "### 後（無い）\n\n（本文なし）" in answers.split("## plan_main/code/q2")[1]


def test_main_writes_both_files_outside_the_repository(tmp_path: Path, capsys):
    base, head = _outputs(tmp_path)
    out = tmp_path / "cmp"
    assert mcp_compare.main(["--base", str(base), "--head", str(head), "--out", str(out)]) == 0
    assert (out / "mcp-compare.md").is_file() and (out / "mcp-answers.md").is_file()
    repo = Path(mcp_compare.__file__).resolve().parents[2]
    assert mcp_compare.main(["--base", str(base), "--head", str(head), "--out", str(repo / "tmp-cmp")]) == 2
    assert not (repo / "tmp-cmp").exists()
