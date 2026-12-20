#!/usr/bin/env python3
"""保存済みの架空 Excel を採点する。実行例は python scripts/bench/author_score.py out.xlsx expected.json [--turn turn.json]

expected.json の例
{"columns":{"id":"申請ID","amount":"金額（円）"},
 "rows":[{"id":"001","amount":49999},{"id":"002","amount":50000},{"id":"003","amount":50001}]}

columns と各行に condition（判定）と evidence（根拠）を個別に足せる。どちらも ID ごとに文字列で完全一致を確かめる。
見出しがそろう表はブックに 1 つ。列順と明細の順は自由。ID は文字列、金額は整数の数値セル。件数・合計は明細から計算する。
ID 列に「件数」「合計」と書いた集計行があれば金額列の値も照合する。期待する ID に同名のものがあれば明細として扱う。
数式は外部参照も含め実行せず、キャッシュに依存しない。判定できないときは要確認。根拠の原本や表の体裁は検査しない。
turn.json は answer_eval の 1 ターンまたは回答の JSON。時間切れの記録がなければファイルの有無から推定しない。
終了コードは合格 0、未作成・内容不足・要確認・時間切れ 1、引数・期待値の不備 2。
"""
from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from lxml.etree import XMLSyntaxError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sherpa.providers.codex.author_outputs import validated_bytes
from sherpa.stop_kind import STOP_KINDS
from sherpa.workspace_limits import MAX_BYTES_DEFAULT


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _expectations(spec: dict) -> tuple[dict, dict]:
    if not isinstance(spec, dict) or set(spec) != {"columns", "rows"}:
        raise ValueError("期待値には columns と rows を指定してください")
    columns, rows = spec["columns"], spec["rows"]
    if (not isinstance(columns, dict) or not {"id", "amount"} <= columns.keys() <= {"id", "amount", "condition", "evidence"}
            or not all(map(_text, columns.values())) or len(set(columns.values())) != len(columns)):
        raise ValueError("columns には重複のない見出しを指定してください（id と amount は必須）")
    if not isinstance(rows, list) or not rows:
        raise ValueError("rows に明細が必要です")
    by_id = {}
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != columns.keys() or type(row["amount"]) is not int
                or not all(_text(row[key]) for key in columns if key != "amount") or row["id"] in by_id):
            raise ValueError("明細の列・文字列・整数の金額・ID の重複を確認してください")
        by_id[row["id"]] = row
    return columns, by_id


def _timed_out(turn: dict | None) -> bool | None:
    if turn is None:
        return None
    if not isinstance(turn, dict) or any(turn.get(k) is not None and not isinstance(turn[k], dict) for k in ("metrics", "limits")):
        raise ValueError("turn に 1 ターンの記録を指定してください")
    kinds = (turn.get("stop_kind"), (turn.get("metrics") or {}).get("stop_kind"))
    wall = (turn.get("limits") or {}).get("wall_clock_hit")
    if ("timeout" in kinds or turn.get("status") == "timeout" or wall is True
            or turn.get("agentic_failure") == "timeout" or turn.get("stop_sent") is True):
        return True
    if wall is False or any(isinstance(k, str) and k in STOP_KINDS for k in kinds):
        return False
    return None


def _result(status: str, *issues: str, count=None, total=None) -> dict:
    return {"artifact_status": status, "issues": sorted(issues), "count": count, "total": total}


def _integer(value) -> bool:
    return type(value) is int or (isinstance(value, float) and value.is_integer())


def _details(rows, indexes: dict, expected: dict) -> dict:
    issues, seen = set(), set()
    count, total = 0, 0
    expected_total = sum(r["amount"] for r in expected.values())
    summaries = {"件数": ("count", len(expected)), "合計": ("total", expected_total)}
    formula = False
    for row in rows:
        cells = {key: row[i] for key, i in indexes.items() if i < len(row)}
        values = {key: cell.value for key, cell in cells.items()}
        if all(v is None for v in values.values()):
            continue
        unknown = {key for key, cell in cells.items() if cell.data_type == "f"}
        formula |= bool(unknown)
        key, amount = values.get("id"), values.get("amount")
        if key in summaries and key not in expected:
            field, wanted = summaries[key]
            if "amount" not in unknown and (not _integer(amount) or amount != wanted):
                issues.add(field)
            continue
        count += 1
        if "amount" in unknown:
            total = None
        elif not _integer(amount):
            issues.add("amount_type")
            total = None
        elif total is not None:
            total += int(amount)
        if "id" in unknown:
            continue
        if key not in expected:
            issues.add("id")
            continue
        if key in seen:
            issues.add("duplicate_id")
        seen.add(key)
        for field, wanted in expected[key].items():
            if field not in unknown and values.get(field) != wanted:
                issues.add(field)
    if count != len(expected):
        issues.add("count")
    if total is not None and total != expected_total:
        issues.add("total")
    status = "insufficient" if issues else "needs_review" if formula else "passed"
    if formula:
        issues.add("formula")
    return _result(status, *issues, count=count, total=total)


def _table(data: bytes, columns: dict, expected: dict) -> dict:
    book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    result = None
    try:
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            rows = sheet.iter_rows()
            for row in rows:
                labels = [cell.value for cell in row]
                if not all(name in labels for name in columns.values()):
                    continue
                if result is not None or any(labels.count(name) != 1 for name in columns.values()):
                    return _result("needs_review", "ambiguous_header")
                indexes = {key: labels.index(name) for key, name in columns.items()}
                result = _details(rows, indexes, expected)
                break
    finally:
        book.close()
    return result or _result("insufficient", "header")


def _artifact(path: Path, columns: dict, expected: dict) -> dict:
    if path.suffix.lower() != ".xlsx":
        raise ValueError("検査する .xlsx のパスを指定してください")
    try:
        data = validated_bytes(path.parent, path, "", MAX_BYTES_DEFAULT)
    except FileNotFoundError:
        return _result("not_created")
    except OSError as exc:
        return _result("needs_review", "read_error", type(exc).__name__)
    except (ValueError, KeyError, TypeError, IndexError, BadZipFile, ParseError, XMLSyntaxError, InvalidFileException) as exc:
        return _result("insufficient", "invalid_workbook", type(exc).__name__)
    return _table(data, columns, expected)


def score_workbook(path: Path, expected: dict, *, turn: dict | None = None) -> dict:
    """時間切れでもファイル単独の採点結果を残す。本文・ファイル名は出力しない。"""
    timed_out = _timed_out(turn)
    result = _artifact(path, *_expectations(expected))
    return {"status": "timeout" if timed_out else result["artifact_status"], "timed_out": timed_out, **result}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="保存した Excel の明細を採点する")
    parser.add_argument("workbook", type=Path)
    parser.add_argument("expected", type=Path)
    parser.add_argument("--turn", type=Path, help="1 ターンの記録 JSON")
    args = parser.parse_args(argv)
    try:
        expected = json.loads(args.expected.read_text(encoding="utf-8"))
        turn = json.loads(args.turn.read_text(encoding="utf-8")) if args.turn else None
        result = score_workbook(args.workbook, expected, turn=turn)
    except (OSError, UnicodeError, json.JSONDecodeError):
        parser.error("期待値または 1 ターンの JSON を読み取れません")
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
