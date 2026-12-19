#!/usr/bin/env python3
"""ledger_eval.py の出力 2 つ（変える前 --base・変えた後 --head）を、質問ごとの道具の呼び出しの数え方で並べた Markdown と、回答の本文を並べた Markdown にする。

読むのは保存済みの試行（result.json・calls.json・answer.json）と、出力の runtime に残る Codex のセッション記録だけ。良し悪しは判定しない。
"""
from __future__ import annotations

import argparse
import collections
import json
from pathlib import Path
import sys

try:
    from scripts.bench import ledger_scoring as scoring
except ImportError:
    import ledger_scoring as scoring

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.reports import conversation_trace as trace  # noqa: E402

# 数える欄（鍵・見出し）。degrade は理由ごとの数の辞書。
COUNT_COLUMNS = (("calls", "呼び出し"), ("repeats", "同じ引数の再呼び出し"), ("refused", "断り"),
                 ("deadline_partial", "期限で途中まで"), ("deadline_stopped", "期限で停止"),
                 ("outer_clipped", "外側の切り詰め"), ("exceptions", "例外"))
DUPLICATE_ERROR = "duplicate_tool_call"


def _json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def session_repeats(session_dir: Path | None) -> tuple[int, int] | None:
    """セッション記録の `mcp_tool_call_end` を (道具, キーの順をそろえた引数の JSON) で数え、(呼び出しの数, 同じ組の 2 回目以降の数)。
    親と下調べ役のスレッドを合わせて数える。記録が無ければ None。"""
    if session_dir is None or not session_dir.is_dir():
        return None
    threads, _ = trace.read_threads(session_dir)
    seen: collections.Counter = collections.Counter()
    for th in threads:
        for _, rec in th.events:
            payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
            if rec.get("type") != "event_msg" or payload.get("type") != "mcp_tool_call_end":
                continue
            inv = payload.get("invocation") if isinstance(payload.get("invocation"), dict) else {}
            key = (str(inv.get("server")), trace._norm_tool(str(inv.get("tool"))),
                   json.dumps(inv.get("arguments"), sort_keys=True, ensure_ascii=False))
            seen[key] += 1
    return sum(seen.values()), sum(n - 1 for n in seen.values())


def call_counts(calls) -> dict:
    """calls.json（調査の記録の `detail.calls`）から数える。記録が無ければ空。"""
    if not isinstance(calls, dict) or "absent" in calls:
        return {}
    route = [r for r in calls.get("route") or [] if isinstance(r, dict)]
    return {"calls": calls.get("calls") if isinstance(calls.get("calls"), int) else None,
            "refused": sum(r.get("error") == DUPLICATE_ERROR for r in route),
            "deadline_partial": sum(r.get("deadline") == "partial" for r in route),
            "deadline_stopped": sum(r.get("deadline") == "stopped" for r in route),
            "outer_clipped": sum(r.get("outer_clipped") is True for r in route),
            "exceptions": sum(isinstance(r.get("exception_code"), str) for r in route),
            "degrade": dict(collections.Counter(r["degrade_reason"] for r in route if isinstance(r.get("degrade_reason"), str))),
            "route_omitted": calls.get("route_omitted") or 0, "missing": calls.get("missing") or 0}


def trial_row(root: Path, base: Path) -> dict:
    """質問 1 件の有効な試行（ledger_scoring.effective_attempt と同じ選び方）を 1 行にする。"""
    chosen = scoring.effective_attempt(scoring.load_attempts(base, root))
    target, result = chosen["dir"], chosen["result"]
    cls = chosen["classification"]["class"]
    calls = _json(target / "calls.json")
    row = {"class": cls, "counted": cls in scoring.COUNTED, "seconds": result.get("wall_seconds"),
           "recall": result.get("recall"), "precision": result.get("precision"),
           "calls_absent": calls.get("absent", "no_file") if not isinstance(calls, dict) or "absent" in calls else None,
           "degrade": {}, **call_counts(calls)}
    counted = session_repeats(scoring.session_dir_for(root, result.get("conversation_id")))
    row["repeats"] = counted[1] if counted else None
    row["session_calls"] = counted[0] if counted else None
    answer = _json(target / "answer.json")
    row["body"] = (answer.get("body") or answer.get("headline") or "") if isinstance(answer, dict) else None
    return row


def collect(root: Path) -> dict[str, dict]:
    """出力のフォルダの trials/<構成>/<system>/<id>/ を質問ごとに読む。"""
    rows = {}
    for base in sorted((root / "trials").glob("*/*/*")):
        if base.is_dir() and scoring.attempt_dirs(base):
            rows["/".join(base.parts[-3:])] = trial_row(root, base)
    return rows


def _num(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.3f}" if value < 10 else f"{value:.0f}"
    return str(value)


def _delta(a, b) -> str:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        d = b - a
        return f"{d:+.3f}" if isinstance(d, float) and abs(d) < 10 else f"{d:+.0f}"
    return ""


def _pair(a, b) -> str:
    d = _delta(a, b)
    return f"{_num(a)} → {_num(b)}" + (f" ({d})" if d else "")


def _reasons(value) -> str:
    if not isinstance(value, dict):
        return "-"
    return ", ".join(f"{k}:{v}" for k, v in sorted(value.items())) or "0"


def _status(row: dict | None) -> str:
    if row is None:
        return "無い"
    label = scoring.LABELS.get(row["class"], row["class"])
    text = label if row["counted"] else f"失敗（{label}）"
    return text + (f"・記録なし({row['calls_absent']})" if row.get("calls_absent") else "")


def _cell(a: dict | None, b: dict | None, key: str) -> str:
    if a is None or b is None:
        return _num((a or b or {}).get(key)) if (a or b) else "-"
    return _pair(a.get(key), b.get(key))


def _total(rows: list[dict], key: str):
    values = [r.get(key) for r in rows if isinstance(r.get(key), (int, float))]
    return sum(values) if values else None


def _mean(rows: list[dict], key: str):
    values = [r[key] for r in rows if r["counted"] and isinstance(r.get(key), (int, float))]
    return sum(values) / len(values) if values else None


def _degrade_total(rows: list[dict]) -> dict:
    out: collections.Counter = collections.Counter()
    for r in rows:
        out.update(r.get("degrade") or {})
    return dict(out)


def compare_markdown(base: dict, head: dict, base_name: str, head_name: str) -> str:
    """質問ごとの 1 行と合計の行。欄は「前 → 後 (差)」。片方にしか無い質問は状態の欄に「無い」と出す。"""
    heads = ["質問", "前の状態", "後の状態", *(h for _, h in COUNT_COLUMNS), "縮退の理由", "秒", "Recall", "Precision"]
    lines = [f"# 道具の呼び出しの前後比較: {base_name} → {head_name}", "",
             "数は試行の calls.json（調査の記録の `detail.calls`）から。「同じ引数の再呼び出し」は Codex のセッション記録の"
             " `mcp_tool_call_end` を、道具とキーの順をそろえた引数の JSON が同じ組で数えた 2 回目以降の数（親と下調べ役の合計）。"
             "片方にしか無い欄は、ある側の値だけを出す。", "",
             "| " + " | ".join(heads) + " |", "|" + "---|" * len(heads)]
    for key in sorted(set(base) | set(head)):
        a, b = base.get(key), head.get(key)
        cells = [key, _status(a), _status(b), *(_cell(a, b, k) for k, _ in COUNT_COLUMNS),
                 f"{_reasons(a['degrade']) if a else '-'} → {_reasons(b['degrade']) if b else '-'}",
                 _cell(a, b, "seconds"), _cell(a, b, "recall"), _cell(a, b, "precision")]
        lines.append("| " + " | ".join(cells) + " |")
    ra, rb = list(base.values()), list(head.values())
    total = ["合計", f"{len(ra)} 問（失敗 {sum(not r['counted'] for r in ra)}）",
             f"{len(rb)} 問（失敗 {sum(not r['counted'] for r in rb)}）",
             *(_pair(_total(ra, k), _total(rb, k)) for k, _ in COUNT_COLUMNS),
             f"{_reasons(_degrade_total(ra))} → {_reasons(_degrade_total(rb))}",
             _pair(_total(ra, "seconds"), _total(rb, "seconds")),
             _pair(_mean(ra, "recall"), _mean(rb, "recall")), _pair(_mean(ra, "precision"), _mean(rb, "precision"))]
    lines += ["| " + " | ".join(total) + " |", "",
              "合計の Recall・Precision は失敗でない試行の平均。秒と数は記録のある試行の合計。"]
    omitted = [k for k in sorted(set(base) | set(head))
               if any((r or {}).get("route_omitted") or (r or {}).get("missing") for r in (base.get(k), head.get(k)))]
    if omitted:
        lines.append("経路の行に上限の省略か記録の欠けがある質問（数は少なめに出る）: " + ", ".join(omitted))
    return "\n".join(lines) + "\n"


def answers_markdown(base: dict, head: dict, base_name: str, head_name: str) -> str:
    """質問ごとに前と後の回答の本文を並べる。"""
    lines = [f"# 回答の本文の前後: {base_name} → {head_name}", ""]
    for key in sorted(set(base) | set(head)):
        lines += [f"## {key}", ""]
        for label, row in (("前", base.get(key)), ("後", head.get(key))):
            lines += [f"### {label}（{_status(row)}）", ""]
            body = row.get("body") if row else None
            lines += [body.strip() if isinstance(body, str) and body.strip() else "（本文なし）", ""]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path, help="変える前の ledger_eval.py の出力のフォルダ")
    parser.add_argument("--head", required=True, type=Path, help="変えた後の ledger_eval.py の出力のフォルダ")
    parser.add_argument("--out", required=True, type=Path, help="書き出すフォルダ（リポジトリの外）。mcp-compare.md と mcp-answers.md を書く")
    args = parser.parse_args(argv)
    out = args.out.expanduser().resolve()
    if any((p / ".git").exists() for p in (out, *out.parents)):
        print("比較の出力はリポジトリの外を指定してください", file=sys.stderr)
        return 2
    roots = [p.expanduser().resolve() for p in (args.base, args.head)]
    for root in roots:
        if not (root / "trials").is_dir():
            print(f"trials のフォルダがありません: {root}", file=sys.stderr)
            return 2
    base, head = (collect(r) for r in roots)
    out.mkdir(parents=True, exist_ok=True)
    names = (roots[0].name, roots[1].name)
    (out / "mcp-compare.md").write_text(compare_markdown(base, head, *names), encoding="utf-8")
    (out / "mcp-answers.md").write_text(answers_markdown(base, head, *names), encoding="utf-8")
    print(f"書き出しました: {out / 'mcp-compare.md'}・{out / 'mcp-answers.md'}（{len(set(base) | set(head))} 問）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
