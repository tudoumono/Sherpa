"""`doc_context.assemble.build` の出力（保存する形の全文）を固定する補助（文脈の中間の形を部品へ分ける前後で出力が変わらないことの網）。

試験（test_context_golden.py）と期待値の作り直し・比べ（scripts/golden/context_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 実物のケース: `_evidence_golden.sources()` の原本ごとに `build(evidence.extract(path), source_name=rel)`。
- 合成のケース: 開発用データで通らない経路を、Evidence IR をコードで組んで通す（名前・文言は架空）。
- 持つ値: `to_json_str(build(ir), ir)` の全文の SHA-256・字数・領域と record とつながりと識別子の言及の数・鍵の版の値。
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import _render_golden as rg

ROOT = rg.ROOT
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "context"
FIXTURE_GOLDEN = GOLDEN_DIR / "fixtures.json"
SYNTHETIC_GOLDEN = GOLDEN_DIR / "synthetic.json"
VERSION_KEYS = ("schema_version", "analyzer_version", "identifier_role_analyzer_version",
                "identifier_metadata_schema_version", "identifier_max_mentions")
read_golden = rg.read_golden
write_golden = rg.write_golden


def fixture_cases() -> list[str]:
    return rg.fixture_cases()


def snapshot(text: str) -> dict:
    payload = json.loads(text)
    key, context = payload["key"], payload["context"]
    records = context["records"]
    return {
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chars": len(text),
        "regions": len(context["regions"]),
        "modes": dict(sorted(Counter(region["mode"] for region in context["regions"]).items())),
        "records": len(records),
        "related_records": len(context["related_records"]),
        "related_links": sum(len(targets) for targets in context["related_records"].values()),
        "record_mentions": sum(record["identifier_mention_count"] for record in records),
        "record_mention_overflow": sum(record["identifier_mention_overflow_count"] for record in records),
        "element_mentions": sum(len(items) for items in context["element_identifier_mentions"].values()),
        "element_sections": len(context["element_sections"]),
        "document_titles": len(context["document_titles"]),
        "versions": {name: key[name] for name in VERSION_KEYS},
    }


def diff_rows(old: dict, new: dict) -> list[str]:
    rows = [f"{name}: {old.get(name)} -> {new.get(name)}" for name in sorted(set(old) | set(new))
            if name not in ("modes", "versions") and old.get(name) != new.get(name)]
    for field in ("modes", "versions"):
        a, b = old.get(field, {}), new.get(field, {})
        rows.extend(f"{field}[{key}]: {a.get(key)} -> {b.get(key)}" for key in sorted(set(a) | set(b))
                    if a.get(key) != b.get(key))
    return rows


def pretty_lines(text: str) -> list[str]:
    """全文を、差分を読める字下げの JSON の行にする。"""
    return json.dumps(json.loads(text), ensure_ascii=False, indent=1).splitlines(True)


# ---- 合成の Evidence IR（`_render_golden._Doc` で組む）----

def _ref(row: int, column: int) -> str:
    return f"{chr(64 + column)}{row}"


def _cell(doc: rg._Doc, name: str, value, *, row: int | None, column: int, parent: str | None, sheet: str | None,
          part: str = "xl/worksheets/sheet1.xml", rows: int = 1, columns: int = 1, ext: dict | None = None) -> str:
    loc_ext: dict[str, Any] = {"column": column, "row_span": rows, "column_span": columns}
    if row is not None:
        loc_ext["row"] = row
    return doc.add(name, "cell", value, part=part, parent=parent, sheet=sheet, ext=ext, loc_ext=loc_ext,
                   cell_range=_ref(row or 1, column) + (f":{_ref((row or 1) + rows - 1, column + columns - 1)}"
                                                         if rows > 1 or columns > 1 else ""))


def _rows(doc: rg._Doc, tag: str, table: str, sheet: str | None, first_row: int, rows: list[tuple],
          part: str = "xl/worksheets/sheet1.xml") -> None:
    """`rows` を `first_row` 行目から 1 列目に詰めて置く（None の欄は置かない）。"""
    for row, values in enumerate(rows, start=first_row):
        for column, value in enumerate(values, start=1):
            if value is not None:
                _cell(doc, f"{tag}{_ref(row, column)}", value, row=row, column=column, parent=table, sheet=sheet,
                      part=part)


def _sheet_table(doc: rg._Doc, tag: str, sheet: str, part: str = "xl/worksheets/sheet1.xml") -> str:
    return doc.add(f"{tag}table", "table", part=part, sheet=sheet, object_id=f"table:{tag}")


def _case_xls_row_labels() -> dict:
    """旧い Excel・行見出しの列の付け足し・同じ行に並ぶ別の領域のつながり・離れた表で付け足しを切る・言及の重なり。"""
    doc = rg._Doc("xls", "context-golden:xls_row_labels")
    sheet = "店別"
    table = _sheet_table(doc, "a", sheet)
    _cell(doc, "note", "期別の集計の例", row=1, column=1, parent=table, sheet=sheet, columns=2)
    _cell(doc, "first", "上期", row=2, column=2, parent=table, sheet=sheet, columns=2)
    _cell(doc, "second", "下期", row=2, column=4, parent=table, sheet=sheet, columns=2)
    _cell(doc, "third", "通期", row=2, column=6, parent=table, sheet=sheet, columns=2)
    _rows(doc, "a", table, sheet, 3, [
        ("支店", "商品コード", "数量", "商品コード", "数量", "商品コード", "数量"),
        ("TK01", "ABC123", 5, "ABC123", "七", "ABC123", 9),
        ("OS-B", "XYZ9", "XYZ9", "QRS8", 2),
    ])
    far = _sheet_table(doc, "b", sheet)
    _cell(doc, "far", "参考の一覧", row=1, column=12, parent=far, sheet=sheet, columns=3)
    for row, values in enumerate((("区分", "名称", "備考"), ("A", "確定", "なし"), ("B", "保留", "あり")), start=2):
        for column, value in enumerate(values, start=12):
            _cell(doc, f"b{_ref(row, column)}", value, row=row, column=column, parent=far, sheet=sheet)
    return {"ir": doc.ir(), "source_name": "集計/店別の集計.xls"}


def _case_xlsx_header_edges() -> dict:
    """見出し行の判定の境目（複数段の見出し・縦結合の見出し・日付の見出し・縦の項目と値・年・確からしさ不足・下に文字が無い行）。"""
    doc = rg._Doc("xlsx", "context-golden:xlsx_header_edges")
    band = _sheet_table(doc, "band", "集計")
    _cell(doc, "bandtitle", "月次集計", row=1, column=1, parent=band, sheet="集計", columns=4)
    _cell(doc, "bandA2", "区分", row=2, column=1, parent=band, sheet="集計")
    _cell(doc, "bandB2", "上期", row=2, column=2, parent=band, sheet="集計", columns=2)
    _cell(doc, "bandD2", "下期", row=2, column=4, parent=band, sheet="集計")
    _rows(doc, "band", band, "集計", 3, [(None, "件数", "金額", "件数"), (True, 10, 200, 5), ("大阪", 3, 40, 1)])

    part2 = "xl/worksheets/sheet2.xml"
    spans = _sheet_table(doc, "span", "区分表", part2)
    _cell(doc, "spanA1", "区分", row=1, column=1, parent=spans, sheet="区分表", part=part2, rows=2)
    _cell(doc, "spanB1", "名称一覧", row=1, column=2, parent=spans, sheet="区分表", part=part2, columns=3)
    _cell(doc, "spanB2", "名称", row=2, column=2, parent=spans, sheet="区分表", part=part2)
    _cell(doc, "spanC2", "件数", row=2, column=3, parent=spans, sheet="区分表", part=part2)
    _cell(doc, "spanD2", "2025-04-01T00:00:00", row=2, column=4, parent=spans, sheet="区分表", part=part2,
          ext={"typed_value": {"type": "date", "value": "2025-04-01"}, "display_status": "rendered",
               "display_value": "2025/04/01"})
    _rows(doc, "span", spans, "区分表", 3, [("甲", "確定", 1, "済み"), ("乙", "保留", 2, "未")], part=part2)
    gap_part = "xl/worksheets/gap.xml"
    gap = _sheet_table(doc, "gap", "空き行", gap_part)
    _cell(doc, "gaptitle", "空き行のある表", row=1, column=1, parent=gap, sheet="空き行", part=gap_part, columns=4)
    _rows(doc, "gap", gap, "空き行", 3, [("区分", "件数", "金額"), ("東京", 1, 2, 3), ("大阪", 4, 5, 6)], part=gap_part)
    deep_part = "xl/worksheets/deep.xml"
    deep = _sheet_table(doc, "deep", "注記の多い表", deep_part)
    _cell(doc, "deeptitle", "注記の多い表", row=1, column=1, parent=deep, sheet="注記の多い表", part=deep_part, columns=3)
    _rows(doc, "deep", deep, "注記の多い表", 2, [("注記1",), ("注記2",), ("注記3",), ("注記4",), ("番号", "名称", "状態"),
                                              ("1", "受付", "済み"), ("2", "審査", "未")], part=deep_part)
    _cell(doc, "rowless", "行の無い値", row=None, column=3, parent=spans, sheet="区分表", part=part2)

    for tag, sheet, rows in (
        ("unit", "設定", [("待ち時間", "30秒"), ("再試行", "3回"), ("上限", "10件")]),
        ("year", "年度", [("開始年", "2024"), ("件数", "12"), ("区分", "A")]),
        ("low", "数値", [(10, 20), (30, 40), (None, None, None, None, None, "備考")]),
        ("tail", "末尾", [("コード", "名称"), ("AB12", "部品"), ("", None)]),
        ("alone", "単独", [("AB12", "CD34"), ("EF56", "GH78")]),
    ):
        part = f"xl/worksheets/{tag}.xml"
        _rows(doc, tag, _sheet_table(doc, tag, sheet, part), sheet, 1, rows, part=part)
    _cell(doc, "tail_date", "2025-04-01T00:00:00", row=1, column=3, parent="evidence:tailtable", sheet="末尾",
          part="xl/worksheets/tail.xml",
          ext={"typed_value": {"type": "date", "value": "2025-04-01"}, "display_status": "rendered", "display_value": ""})
    _cell(doc, "tail_none", None, row=3, column=2, parent="evidence:tailtable", sheet="末尾",
          part="xl/worksheets/tail.xml")
    _cell(doc, "orphan", "親の無いセル", row=1, column=1, parent=None, sheet="単独", part="xl/worksheets/alone.xml")
    empty = _sheet_table(doc, "norow", "行なし", "xl/worksheets/norow.xml")
    _cell(doc, "norow", "列だけのセル", row=None, column=1, parent=empty, sheet="行なし", part="xl/worksheets/norow.xml")
    return {"ir": doc.ir(), "source_name": "集計/見出しの境目.xlsx"}


def _case_xlsx_identifier_overflow() -> dict:
    """1 つの record の識別子の言及が上限（128 件）を超える（2 つ目のセルの途中であふれる）。"""
    doc = rg._Doc("xlsx", "context-golden:xlsx_identifier_overflow")
    table = _sheet_table(doc, "o", "言及")
    many = " ".join(f"K{index}" for index in range(100))
    more = " ".join(f"M{index}" for index in range(50))
    _rows(doc, "o", table, "言及", 1, [("コード", "メモ", "補足"), ("AB12", many, more), ("CD34", "参照先: EF56", "")])
    return {"ir": doc.ir(), "source_name": "言及の多い表.xlsx"}


def _case_xlsx_many_rows() -> dict:
    """保存の分割（512 件）をまたぐ record・つながり・言及（同じ行の 2 つの領域が同じ識別子を持つ）。"""
    doc = rg._Doc("xlsx", "context-golden:xlsx_many_rows")
    table = _sheet_table(doc, "m", "明細")
    _cell(doc, "front", "前半", row=1, column=1, parent=table, sheet="明細", columns=2)
    _cell(doc, "back", "後半", row=1, column=3, parent=table, sheet="明細", columns=2)
    rows = [("コード", "名称", "コード", "名称")]
    rows += [(f"R{index:04d}", f"品目{index}", f"R{index:04d}", f"別名{index}") for index in range(1, 601)]
    _rows(doc, "m", table, "明細", 2, rows)
    return {"ir": doc.ir(), "source_name": "大きい明細.xlsx"}


def _case_xlsx_related_limit() -> dict:
    """つながりを作る識別子の件数の上限の境目（20 件の record に出る識別子はつなぎ、21 件はつながない）。"""
    doc = rg._Doc("xlsx", "context-golden:xlsx_related_limit")
    for tag, sheet, code, front_rows, back_rows in (("p", "上限内", "LK20", 10, 10), ("q", "上限超え", "LK21", 11, 10)):
        part = f"xl/worksheets/{tag}.xml"
        table = _sheet_table(doc, tag, sheet, part)
        _cell(doc, f"{tag}front", "前半", row=1, column=1, parent=table, sheet=sheet, part=part, columns=2)
        _cell(doc, f"{tag}back", "後半", row=1, column=3, parent=table, sheet=sheet, part=part, columns=2)
        rows = [("コード", "名称", "コード", "名称")]
        rows += [(code, f"品目{index}") + ((code, f"別名{index}") if index <= back_rows else ())
                 for index in range(1, front_rows + 1)]
        _rows(doc, tag, table, sheet, 2, rows, part=part)
    return {"ir": doc.ir(), "source_name": "つながりの上限.xlsx"}


def _case_doc_outline() -> dict:
    """旧い Word・見出しの段の飛び・入れ子の表の節・本文の識別子（参照の印・長すぎる候補）。"""
    doc = rg._Doc("doc", "context-golden:doc_outline")
    part, adapter = "word/document.xml", {"origin": "document-ir-v2-adapter"}
    doc.add("h1", "heading", "運用の手順", part=part, ext=adapter, loc_ext={"document_ir_source_map": {"level": 1}})
    doc.add("p1", "paragraph", "画面の 遷移先: SC100, SC200", part=part, ext=adapter)
    doc.add("h3", "heading", "詳細", part=part, ext=adapter, loc_ext={"document_ir_source_map": {"level": 3}})
    doc.add("p2", "paragraph", "長い記号 Z9" + "a" * 300 + " と JB0042 を使う。", part=part, ext=adapter)
    outer = doc.add("t1", "table", part=part, ext=adapter, object_id="table:1")
    _rows(doc, "t1", outer, None, 1, [("項目", "値"), ("処理ID", "JB0042"), ("参照", "JB0043")], part=part)
    inner = doc.add("t2", "table", part=part, parent=outer, object_id="table:2")
    _rows(doc, "t2", inner, None, 1, [("区分", "名称"), ("A1", "甲"), ("B2", "乙")], part=part)
    return {"ir": doc.ir(), "source_name": "設計/運用の手順.doc"}


def _case_ppt_title() -> dict:
    """旧い PowerPoint・スライドの題名の選び方・名前のある表の題名。"""
    doc = rg._Doc("ppt", "context-golden:ppt_title")
    part = "ppt/slides/slide1.xml"
    slide = doc.add("s1", "slide", part=part, slide=1, object_id="slide:1")
    doc.add("note", "shape", "補足", part=part, parent=slide, slide=1, object_id=2, bbox=[0, 10, 100, 20])
    doc.add("title", "shape", "月次の報告", part=part, parent=slide, slide=1, object_id=3, bbox=[0, 20, 100, 40],
            ext={"name": "タイトル 1"})
    doc.add("adapted", "shape", "束ねた図形", part=part, slide=1, bbox=[0, 0, 10, 10],
            ext={"origin": "document-ir-v2-adapter"})
    table = doc.add("tbl", "table", part=part, parent=slide, slide=1, object_id=4, ext={"name": "受注の表"})
    for row, values in enumerate((("番号", "状態"), ("OD001", "完了"), ("OD002", "保留")), start=1):
        for column, value in enumerate(values, start=1):
            doc.add(f"c{row}{column}", "cell", value, part=part, parent=table, slide=1,
                    loc_ext={"row": row, "column": column})
    return {"ir": doc.ir(), "source_name": "月次の報告.ppt"}


def _case_pdf_page() -> dict:
    """PDF のページの題名（空の文字を飛ばす）と表。"""
    doc = rg._Doc("pdf", "context-golden:pdf_page")
    doc.add("pg1", "page", part="page:1", page=1, bbox=[0, 0, 595, 842])
    doc.add("blank", "positioned_text", "", part="page:1", page=1, bbox=[50, 820, 545, 832])
    doc.add("top", "positioned_text", "障害の記録", part="page:1", page=1, bbox=[50, 800, 545, 812])
    doc.add("body", "positioned_text", "エラー番号 ERR1001 の対応", part="page:1", page=1, bbox=[50, 700, 545, 712])
    table = doc.add("tbl", "table", part="page:1", page=1, object_id="table:1")
    for row, values in enumerate((("番号", "対応"), ("ERR1001", "再実行"), ("ERR1002", "連絡")), start=1):
        for column, value in enumerate(values, start=1):
            doc.add(f"c{row}{column}", "cell", value, part="page:1", page=1, parent=table,
                    loc_ext={"row": row, "column": column})
    return {"ir": doc.ir(), "source_name": "障害の記録.pdf"}


def _case_txt_identifiers() -> dict:
    """対象外の形式（文書の文脈だけを返す早い戻り）と、要素ごとの言及の上限。"""
    doc = rg._Doc("txt", "context-golden:txt_identifiers")
    doc.add("p1", "paragraph", "処理 AB12 と CD34、遷移先: EF56", part="body")
    doc.add("p2", "paragraph", " ".join(f"N{index}" for index in range(140)), part="body")
    doc.add("p3", "paragraph", "識別子の無い文", part="body")
    return {"ir": doc.ir(), "source_name": "メモ.txt"}


SYNTHETIC: dict[str, Callable[[], dict]] = {
    "xls_row_labels": _case_xls_row_labels,
    "xlsx_header_edges": _case_xlsx_header_edges,
    "xlsx_identifier_overflow": _case_xlsx_identifier_overflow,
    "xlsx_many_rows": _case_xlsx_many_rows,
    "xlsx_related_limit": _case_xlsx_related_limit,
    "doc_outline": _case_doc_outline,
    "ppt_title": _case_ppt_title,
    "pdf_page": _case_pdf_page,
    "txt_identifiers": _case_txt_identifiers,
}


def synthetic_cases() -> list[str]:
    return list(SYNTHETIC)


def case_input(name: str) -> dict:
    """ケースの `build` の引数（`ir` と `source_name`）。実物は ROOT 相対のパス、合成は `SYNTHETIC` の名前。"""
    if name in SYNTHETIC:
        return SYNTHETIC[name]()
    from sherpa.ingest import evidence
    return {"ir": evidence.extract(ROOT / name), "source_name": name}


def build_case(name: str):
    """ケースの (Context IR, Evidence IR, source_name)。"""
    from sherpa.ingest.doc_context import storage, assemble
    kwargs = case_input(name)
    return assemble.build(kwargs["ir"], source_name=kwargs["source_name"]), kwargs["ir"], kwargs["source_name"]


def case_text(name: str) -> str:
    """ケースの保存する形の全文（`doc_context.storage.to_json_str`）。"""
    from sherpa.ingest.doc_context import storage, assemble
    context, ir, _source_name = build_case(name)
    return storage.to_json_str(context, ir)
