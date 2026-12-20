#!/usr/bin/env python3
"""架空資料の調査で、検索・原本読取・計画書の確認済み行・回答の引用を位置ごとに照合する。

python -m scripts.bench.ledger_evidence 試行フォルダ 期待箇所.json
python -m scripts.bench.ledger_evidence 会話トレース.jsonl 期待箇所.json --answer-id 6

期待箇所は資料フォルダ相対の例 {"source":["現行/a.cbl:7-9"],"spec_doc":["現行/b.xlsx:表!A1:B3"],
"regulation":["現行/c.pdf:2ページ"],"incident":[]}。空配列は該当なし、省略は欠測。
試行は ledger_eval の 1 回分（calls.json・answer.json・plan.md・result.json）。
conversation_trace の伏せ字なしの turn だけでは計画書と回答本文は欠測。

検索は資料単位。読取は読み取り道具の結果の行範囲、Office・PDF は出典に残った取得位置で照合する。
前後の行を読む道具の指定範囲は使わず、検索行と区別できる取得位置だけを使う。
台帳と引用には位置が必要。資料名の言及・検索断片・シェルの実行から原本の読取は推測しない。
種別ごとに読取・確認済み行・引用がそろったかを示す。ソースの不足は他の種別で補わない。
直接読取に検索は必須でない。主張の正しさ・資料間の矛盾の判断は含まない。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.bench import ledger_eval, ledger_scoring
from sherpa import answer_shape, citation_marks, retrieval_ledger, tool_call_log
from sherpa.providers.codex import call_log, plan_ledger


KINDS = ("source", "spec_doc", "regulation", "incident")
YES, NO, MISSING, NA = "確認済み", "未確認", "欠測", "該当なし"


def _rows(value):
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _split(ref):
    if not isinstance(ref, str):
        return None, ""
    path, _, position = ref.strip().strip("`").partition(":")
    return retrieval_ledger.doc_key(path), position.strip()


def _lines(position):
    if not isinstance(position, str):
        return []
    parts = position.split(",")
    if not all(call_log.merge_line_ranges([part]) for part in parts):
        return []
    return call_log.merge_line_ranges(parts)


def _sheet_includes(actual: str, expected: str) -> bool:
    from openpyxl.utils.cell import range_boundaries

    def rect(text):
        sheet, _, cells = text.rpartition("!")
        if sheet and re.fullmatch(r"\$?[A-Z]{1,3}\$?[1-9]\d{0,6}(?::\$?[A-Z]{1,3}\$?[1-9]\d{0,6})?", cells.upper()):
            return sheet, range_boundaries(cells)
        return None

    outer, inner = rect(actual), rect(expected)
    if not outer or not inner or outer[0] != inner[0]:
        return False
    left, top, right, bottom = outer[1]
    a, b, c, d = inner[1]
    return left <= a <= c <= right <= 16384 and top <= b <= d <= bottom <= 1048576


def _covers(positions, expected):
    lines = _lines(expected)
    if lines:
        ranges = retrieval_ledger.merge_ranges([pair for p in positions for pair in _lines(p)])
        return all(any(a <= start <= end <= b for a, b in ranges) for start, end in lines)
    for pos in positions:
        if not isinstance(pos, str):
            continue
        if pos == expected:
            return True
        if re.fullmatch(r"[1-9]\d*ページ", expected) and pos == expected.replace("ページ", " ページ"):
            return True
        span = re.match(r"paragraphs\[(\d{1,9})-(\d{1,9})\]", pos)
        if span and re.fullmatch(r"段落\d{1,9}", expected) and int(span[1]) <= int(expected[2:]) <= int(span[2]):
            return True
        slides = re.fullmatch(r"slides\[([\d,]+)\]", pos)
        if slides and expected.startswith("スライド") and expected[4:] in slides[1].split(","):
            return True
    return False


def _targets(expected):
    if not isinstance(expected, dict) or not expected or set(expected) - set(KINDS):
        raise ValueError("期待箇所には source・spec_doc・regulation・incident を指定してください")
    for kind in KINDS:
        refs = expected.get(kind, [])
        if not isinstance(refs, list):
            raise ValueError("種別ごとにパスと位置の配列が必要です")
        for ref in refs:
            path, pos = _split(ref)
            if not path or not pos or pos.startswith(("/", "\\")):
                raise ValueError("資料フォルダ内の相対パスと位置が必要です")
            if kind == "source" and not _lines(pos):
                raise ValueError("ソースの位置には行番号が必要です")
            yield kind, ref, path, pos


def _recorded(hit, available):
    return YES if hit else NO if available else MISSING


def _route(calls, answer):
    rows = _rows(calls.get("route"))
    complete = (isinstance(calls.get("route"), list) and len(rows) == len(calls["route"])
                and calls.get("missing") == 0 and calls.get("calls", len(rows)) == len(rows)
                and not calls.get("route_omitted"))
    stats = answer.get("call_stats")
    if stats is not None:
        observed = ledger_scoring.observed_tools(stats)
        complete &= observed["observation_complete"] and observed["diagnostics"]["recorded_calls"] == len(rows)
    found = {r["path"] for r in answer_shape.found_docs_of(answer)}
    found.update(r.get("doc") for r in _rows(calls.get("found")) if isinstance(r.get("doc"), str))
    search_ok = complete and not any(calls.get(k) for k in ("found_more", "found_hidden", "found_hits_omitted"))
    read_ok = complete and not calls.get("opened_unknown")
    reads = {}
    grep = set()
    for row in rows:
        tool, status = row.get("tool"), row.get("status")
        docs = _rows(row.get("docs"))
        missing = (any(row.get(k) for k in ("docs_hidden", "docs_omitted", "detail_dropped"))
                   or status not in ("ok", "error", "truncated"))
        if tool in tool_call_log.FOUND_TOOLS:
            search_ok &= not missing
            if status in ("ok", "truncated"):
                paths = {d["doc"] for d in docs if isinstance(d.get("doc"), str)}
                found.update(paths)
                if tool == "ripgrep_search":
                    grep.update(paths)
        elif tool in tool_call_log.OPEN_TOOLS:
            read_ok &= not missing
            if (status == "ok" and not row.get("outer_clipped") and not row.get("deadline")
                    and "文字目" not in str(row.get("range"))):
                for doc in docs:
                    if isinstance(doc.get("doc"), str):
                        reads.setdefault(doc["doc"], []).append((tool, doc.get("range")))
    marks = answer.get("tool_marks") or {}
    if any(marks.get(k) for k in ("outer_clipped", "deadline_partial", "deadline_stopped")):
        return found, {}, search_ok, False, grep
    return found, reads, search_ok, read_ok, grep


def _read(pos, opened, row, available, isolated):
    positions = row.get("positions")
    recorded = row.get("group") in ("回答の根拠", "その他の参考資料") and not row.get("reason")
    if _lines(pos):
        ranges = [r for tool, r in opened if tool in ("read_doc", "read_around", "file_head")]
        if _covers(ranges, pos):
            return YES
        if all(_lines(r) for r in ranges):
            return _recorded(False, available)
        # 取得行には grep の命中行も含まれる。読み取りだけの資料で使う。
        if not (isolated and recorded and isinstance(positions, list)):
            return MISSING
        lines = [p[1:] for p in positions if isinstance(p, str) and p.startswith("行")]
        return _recorded(_covers(lines, pos), available and bool(lines))
    if not any(tool in ("xlsx_range", "docx_paragraphs", "pptx_slides", "pdf_pages", "pdf_page_ocr")
               for tool, _ in opened):
        return _recorded(False, available)
    if not isinstance(positions, list) or row.get("group") == "記録不足":
        return MISSING
    if recorded and "!" in pos and any(tool == "xlsx_range" for tool, _ in opened):
        if any(isinstance(p, str) and _sheet_includes(p, pos) for p in positions):
            return YES
    return _recorded(recorded and _covers(positions, pos), available)


def _plan_refs(plan):
    refs = []
    for row in plan.rows:
        if row.mark != "x" or row.malformed or row.missing_evidence:
            continue
        refs.extend(("source", *_split(ref)) for ref in row.sources)
        for sub in row.subs:
            match = re.fullmatch(r"(spec_doc|log_config|definition)\s*[:：]\s*(.+)", sub)
            if match:
                refs.extend((match[1], *_split(ref)) for ref in re.split("[;；]", match[2]))
    return refs


def _citations(answer, paths):
    index = {}
    for path in paths:
        index.setdefault(Path(path).name, []).append(path)
    body = answer.get("body", answer.get("headline"))
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    marks = citation_marks.inline_marks(body, index) if isinstance(body, str) else []
    refs = [_split(m["raw"]) for m in marks]
    visible = isinstance(body, str) and bool(body.strip())
    for row in _rows(data.get("reconciliation")):
        if not isinstance(row.get("item"), str) or not row["item"].strip():
            continue
        if row.get("verdict") not in ("match", "mismatch", "spec_missing", "source_missing", "unverified"):
            continue
        visible = True
        for side in ("source", "spec"):
            item = row.get(side)
            if isinstance(item, dict):
                refs.extend((ref.get("doc_id"), _displayed_position(ref)) for ref in [item, *_rows(item.get("also"))])
    return refs, visible


def _displayed_position(ref):
    """照合表で利用者に表示する位置。"""
    if isinstance(ref.get("loc"), str) and ref["loc"]:
        return ref["loc"]
    first, last = ref.get("line"), ref.get("line_end")
    if type(first) is int and first > 0:
        return f"{first}-{last}" if type(last) is int and last > first else str(first)
    return ""


def _summary(rows):
    states = {row[key] for row in rows for key in ("read", "checked", "cited")}
    return NO if NO in states else MISSING if MISSING in states else YES


def compare(expected: dict, calls: dict | None, answer: dict | None, plan_text: str | None) -> dict:
    """1 回分の証跡を、種別ごとに指定された期待箇所と照合する。"""
    targets = list(_targets(expected))
    plan = plan_ledger.parse_plan(plan_text)
    checked = _plan_refs(plan)
    answer = answer or {}
    found, reads, search_ok, read_ok, grep = _route(calls or {}, answer)
    data = answer.get("data") if isinstance(answer.get("data"), dict) else {}
    quotes_with_positions = {c["doc_id"] for c in _rows(data.get("citations")) if isinstance(c.get("doc_id"), str)}
    sources = {row["path"]: row for row in _rows(answer.get("source_rows"))
               if isinstance(row.get("path"), str) and row["path"] not in quotes_with_positions}
    cited, has_answer = _citations(answer, {path for _, _, path, _ in targets})
    rows = []
    for kind, ref, path, pos in targets:
        ledger = [p for typ, doc, p in checked if doc == path and (typ == "source") == (kind == "source")]
        quotes = [p for doc, p in cited if doc == path]
        reliable = len(path) < retrieval_ledger.CLIPPED_NAME_LEN
        read = _read(pos, reads.get(path, []), sources.get(path, {}), read_ok, search_ok and path not in grep)
        rows.append({"kind": kind, "ref": ref,
                     "found": _recorded(path in found, search_ok) if reliable else MISSING,
                     "read": read if reliable else MISSING,
                     "checked": _recorded(_covers(ledger, pos), plan.has_population),
                     "cited": _recorded(_covers(quotes, pos), has_answer)})
    by_kind = {}
    for kind in KINDS:
        selected = [r for r in rows if r["kind"] == kind]
        by_kind[kind] = _summary(selected) if selected else NA if kind in expected else MISSING
    return {"by_kind": by_kind, "rows": rows}


def _trace(path, answer_id):
    turn = None
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("kind") == "meta" and row.get("mask"):
                raise ValueError("伏せ字のトレースは相対パスと照合できません")
            if row.get("kind") == "turn" and (answer_id is None or row.get("answer_id") == answer_id):
                if turn is not None:
                    raise ValueError("対象が複数あります。--answer-id で 1 回分を指定してください")
                turn = row
    if turn is None:
        raise ValueError("該当する turn がありません")
    return turn


def replay(target: Path, expected: dict, *, answer_id: int | None = None) -> dict:
    """ledger_eval の試行フォルダまたは conversation_trace の JSONL から 1 回分を読む。"""
    if target.is_file():
        turn = _trace(target, answer_id)
        calls = {**(turn.get("calls") or {}), "route": turn.get("route"), "found": turn.get("found")}
        answer = {"call_stats": turn.get("call_stats"), "tool_marks": turn.get("tool_marks"),
                  "found_docs": [{"path": path} for path in turn.get("found_docs") or []]}
        return {"answer_id": turn.get("answer_id"), **compare(expected, calls, answer, None)}
    if answer_id is not None or not target.is_dir():
        raise ValueError("試行フォルダまたは会話トレースの JSONL を指定してください")

    def record(name):
        path = target / name
        return ledger_eval.load(path) if path.is_file() else None

    answer, calls, result = record("answer.json"), record("calls.json"), record("result.json")
    plan = target / "plan.md"
    text = plan.read_text(encoding="utf-8") if plan.is_file() else None
    state = ledger_scoring.end_state((result or {}).get("classification") or {}, answer)
    return {"end_state": state, **compare(expected, calls, answer, text)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="架空の調査記録と期待箇所を照合する")
    parser.add_argument("target", type=Path, help="試行フォルダまたは会話トレースの JSONL")
    parser.add_argument("expected", type=Path, help="資料種別ごとの期待箇所の JSON")
    parser.add_argument("--answer-id", type=int, help="トレース中の回答 ID")
    args = parser.parse_args(argv)
    try:
        report = replay(args.target, ledger_eval.load(args.expected), answer_id=args.answer_id)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
