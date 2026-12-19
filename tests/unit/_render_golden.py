"""`rag_render.api.render` の出力（rag.md と chunk）を固定する補助（描画を部品へ分ける前後で出力が変わらないことの網）。

試験（test_render_golden.py）と期待値の作り直し・比べ（scripts/golden/render_golden.py）が共用する。test_ 接頭辞でないので収集されない。

- 実物のケース: `_evidence_golden.sources()` の原本ごとに `render(evidence.extract(path), source_name=rel)`。
- 合成のケース: 開発用データで通らない経路を、Evidence IR をコードで組んで通す（名前・文言は架空）。
- 持つ値: Markdown と chunk の列（1 件ずつ `sort_keys` の JSON）の SHA-256・件数・`content_type` ごとの件数・`coverage_summary`。
  ID（`record_id`・`chunk_id`）も比べる対象に含む。
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import _evidence_golden as eg

ROOT = eg.ROOT
GOLDEN_DIR = Path(__file__).resolve().parent / "goldens" / "render"
FIXTURE_GOLDEN = GOLDEN_DIR / "fixtures.json"
SYNTHETIC_GOLDEN = GOLDEN_DIR / "synthetic.json"
_PARSER_ID = "render-golden-synthetic"


def fixture_cases() -> list[str]:
    return eg.sources()


def chunk_lines(chunks: list[dict]) -> list[str]:
    return [json.dumps(chunk, ensure_ascii=False, sort_keys=True) for chunk in chunks]


def snapshot(rendered) -> dict:
    lines = chunk_lines(rendered.chunks)
    return {
        "markdown_sha256": hashlib.sha256(rendered.markdown.encode("utf-8")).hexdigest(),
        "markdown_chars": len(rendered.markdown),
        "chunks_sha256": hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest(),
        "chunks": len(rendered.chunks),
        "content_types": dict(sorted(Counter(chunk["content_type"] for chunk in rendered.chunks).items())),
        "coverage_summary": dict(rendered.coverage_summary),
    }


def diff_rows(old: dict, new: dict) -> list[str]:
    rows = []
    for key in ("markdown_sha256", "chunks_sha256", "markdown_chars", "chunks"):
        if old.get(key) != new.get(key):
            rows.append(f"{key}: {old.get(key)} -> {new.get(key)}")
    for field in ("content_types", "coverage_summary"):
        a, b = old.get(field, {}), new.get(field, {})
        for key in sorted(set(a) | set(b)):
            if a.get(key, 0) != b.get(key, 0):
                rows.append(f"{field}[{key}]: {a.get(key, 0)} -> {b.get(key, 0)}")
    return rows


def read_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_golden(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# ---- 合成の Evidence IR ----

def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Doc:
    """合成の Evidence IR を組む。要素ごとに位置から coverage を作り、ID は名前から決める。"""

    def __init__(self, file_type: str, seed: str):
        from sherpa.ingest import evidence_ir as IR
        self.IR = IR
        self.file_type = file_type
        self.source = IR.EvidenceSource(file_type=file_type, content_hash=_sha(seed))
        self.elements: list = []
        self.relations: list = []
        self.coverage: dict[str, Any] = {}

    def _cover(self, scope: str, kind: str, locator, status="extracted", basis="structured",
               reason="content_extracted", detail=None) -> str:
        cid = self.IR.make_coverage_id(scope, kind, locator)
        self.coverage.setdefault(cid, self.IR.CoverageItem(
            coverage_id=cid, scope=scope, detected_kind=kind, locator=locator, status=status,
            content_basis=basis, reason_code=reason, parser_id=_PARSER_ID, detail=detail or {}))
        return cid

    def add(self, name: str, etype: str, value=None, *, part: str, parent: str | None = None,
            visibility: str = "visible", lifecycle: str = "active", ext: dict | None = None,
            loc_ext: dict | None = None, pixel: bool = False, **loc) -> str:
        locator = self.IR.Locator(part=part, extension=loc_ext or {}, **loc)
        cid = (self._cover("element", etype, locator, "metadata_only", "pixel_only", "image_content_uninterpreted")
               if pixel else self._cover("element", etype, locator))
        eid = f"evidence:{name}"
        self.elements.append(self.IR.EvidenceElement(
            element_id=eid, type=etype, parent_id=parent, order=len(self.elements) + 1, value=value,
            locator=locator, coverage_id=cid, visibility=visibility, lifecycle=lifecycle, extension=ext or {}))
        return eid

    def cell(self, name: str, value, *, sheet: str, row: int, column: int, parent: str, ext: dict | None = None,
             part: str = "xl/worksheets/sheet1.xml") -> str:
        ref = f"{'ABCDEFGH'[column - 1]}{row}"
        return self.add(name, "cell", value, part=part, parent=parent, sheet=sheet, cell_range=ref, ext=ext,
                        loc_ext={"row": row, "column": column, "row_span": 1, "column_span": 1})

    def notice(self, kind: str, status: str, basis: str, reason: str, detail: dict | None = None,
               part: str = "xl/workbook.xml", **loc) -> None:
        self._cover("part", kind, self.IR.Locator(part=part, **loc), status, basis, reason, detail)

    def relate(self, name: str, rtype: str, source: str, target: str, ext: dict | None = None) -> None:
        self.relations.append(self.IR.EvidenceRelation(
            relation_id=f"relation:{name}", type=rtype, source_id=source, target_id=target,
            evidence_ids=[source, target], confidence=1.0, extension=ext or {}))

    def ir(self):
        return self.IR.EvidenceIR(
            schema_version=self.IR.EVIDENCE_IR_SCHEMA_VERSION, parser_profile=self.IR.EVIDENCE_PARSER_PROFILE,
            source=self.source, elements=list(self.elements), relations=list(self.relations),
            coverage=list(self.coverage.values()))


def _prose(n: int, tag: str) -> str:
    """句点で区切った架空の本文を `n` 字ちょうどで返す。"""
    unit = f"{tag}の手順を確認する。"
    return (unit * (n // len(unit) + 1))[:n]


def _bracketed_long(tag: str, n: int, label: str) -> str:
    """分割位置（1,200 字）をまたぐ状態の括りを含む長文。"""
    head = _prose(1100, tag)
    return head + f"【{label}：" + _prose(300, "旧" + tag) + "】" + _prose(n - 1100 - 304 - len(label), tag)


def _bracket_edges() -> list[str]:
    """分割の境界の扱いを通す長文（区切りが括りの中にある・括りが 1 片より長い・続きの片が次の括りの手前で切れる）。"""
    closes_early = _prose(800, "前段") + "【取り消し線：" + _prose(200, "旧段") + "】" + "あ" * 400 + _prose(300, "後段")
    long_hidden = "【非表示：" + "あ" * 1494 + "】"
    nested = long_hidden + "う" * (2370 - len(long_hidden)) + "【取り消し線：" + "え" * 17 + "】" + "【取り消し線：" + "お" * 1300 + "】"
    return [closes_early, nested, "い" * 2500]


def _xlsx_sheet(doc: _Doc, sheet: str, index: int, *, hidden_reason: str | None = None) -> tuple[str, str]:
    ext = {"visibility_reason": hidden_reason} if hidden_reason else {}
    sheet_id = doc.add(f"sheet{index}", "sheet", part="xl/workbook.xml", sheet=sheet, object_id=f"sheet:{index}",
                       visibility="hidden" if hidden_reason else "visible", ext=ext)
    table_id = doc.add(f"table{index}", "table", part="xl/workbook.xml", parent=sheet_id, sheet=sheet,
                       cell_range="A1:D7", object_id=f"table:{index}")
    return sheet_id, table_id


def _case_xlsx_values() -> dict:
    """値の型・Excel の表示値と数式・長いセルの分割・長い行の束ね・覆いの行の省略・非表示のシート。"""
    doc = _Doc("xlsx", "render-golden:xlsx_values")
    _sheet, table = _xlsx_sheet(doc, "受注明細", 1)
    for column, header in enumerate(("受注番号", "数量", "単価", "備考"), start=1):
        doc.cell(f"h{column}", header, sheet="受注明細", row=1, column=column, parent=table)
    rows = [
        ("ORD-0001", 12, 1.5, "通常の受注"),
        ("ORD-0002", 3, 45900, _bracketed_long("備考", 1500, "取り消し線")),
        ("ORD-0003", None, ["A", 1], {"区分": "保留", "件数": 2}),
        ("ORD-0004", _prose(900, "数量"), _prose(900, "単価"), _prose(900, "備考")),
        ("ORD-0005", 7, 2.25, "覆われた値"),
        ("ORD-0006", 1, 1.0, "え" * 1500),
    ]
    for row, values in enumerate(rows, start=2):
        for column, value in enumerate(values, start=1):
            ext = None
            if (row, column) == (3, 3):
                ext = {"raw_value": 45900, "typed_value": 45900, "formula": "=B3*15300", "cached_value": 45900,
                       "number_format": "yyyy/mm/dd", "display_value": "2025/09/01", "display_source": "number_format",
                       "display_status": "rendered", "display_reason": "date_format"}
            elif (row, column) == (2, 3):
                ext = {"raw_value": 1.5, "number_format": "General", "display_value": "1.5", "display_status": "supported"}
            elif (row, column) == (6, 3):
                ext = {"raw_value": 2.25, "number_format": "0.0", "display_status": "unsupported",
                       "display_reason": "format_not_supported"}
            elif (row, column) == (6, 4):
                ext = {"visibility_reason": "occluded_by_shape",
                       "occluded_by": {"text": _prose(150, "前面の図形")},
                       "floating_anchors": [*({"text": _prose(120, f"前面の札{i}"), "behind_doc": False} for i in range(4)),
                                            {"name": "背面の画像", "behind_doc": True}, "壊れた値", {"text": ""}]}
            elif (row, column) == (5, 2):
                ext = {"raw_value": 1200, "number_format": "General", "display_value": "１，２００", "display_status": "rendered"}
            doc.cell(f"c{row}{column}", value, sheet="受注明細", row=row, column=column, parent=table, ext=ext)
    _hidden, table2 = _xlsx_sheet(doc, "区分表", 2, hidden_reason="very_hidden")
    for row, values in enumerate((("区分コード", "名称"), ("A", "確定"), ("B", "保留")), start=1):
        for column, value in enumerate(values, start=1):
            doc.cell(f"k{row}{column}", value, sheet="区分表", row=row, column=column, parent=table2,
                     part="xl/worksheets/sheet2.xml")
    _hidden3, table3 = _xlsx_sheet(doc, "旧区分", 3, hidden_reason="hidden_sheet")
    doc.cell("o11", "旧区分コード", sheet="旧区分", row=1, column=1, parent=table3, part="xl/worksheets/sheet3.xml")
    doc.cell("o21", "Z", sheet="旧区分", row=2, column=1, parent=table3, part="xl/worksheets/sheet3.xml")
    doc.add("sh1", "shape", "合計欄の注記", part="xl/drawings/drawing1.xml", sheet="受注明細", object_id=4,
            ext={"name": "注記の枠", "raw_value": "合計欄の注記", "number_format": "@", "display_status": "supported"})
    doc.add("sh2", "shape", "名前の無い注記", part="xl/drawings/drawing1.xml", sheet="受注明細", object_id=5,
            ext={"raw_value": "名前の無い注記", "number_format": "General"})
    return {"ir": doc.ir(), "source_name": "受注台帳.xlsx"}


def _docx_textboxes(doc: _Doc, part: str) -> None:
    """同じ図形の textbox・浮動 textbox・VML を 3 通り（束ねる・状態つきで子を残す・ID が合わず束ねない）置く。"""
    plain = "受付窓口\n平日 9時から17時"
    doc.add("tb1", "textbox", plain, part=part, loc_ext={"document_ir_source_map": {"object_ids": [5]}})
    doc.add("ftb1", "floating_textbox", "受付窓口 平日 9時から17時", part=part, object_id=5)
    doc.add("vml1", "vml_shape", plain, part=part, object_id=5, ext={"name": "受付の枠"})
    stated = "【取り消し線：旧窓口】新窓口"
    doc.add("tb2", "textbox", stated, part=part, loc_ext={"document_ir_source_map": {"object_ids": [6]}},
            ext={"floating_anchors": [{"text": "前面の注記", "behind_doc": False}]})
    doc.add("ftb2", "floating_textbox", "旧窓口新窓口", part=part, object_id=6)
    doc.add("tb3", "textbox", "照合しない枠", part=part, loc_ext={"document_ir_source_map": {"object_ids": [99]}})
    doc.add("ftb3", "floating_textbox", "照合しない枠", part=part, object_id=8)
    doc.add("tb4", "textbox", "同じ文字の枠", part=part, loc_ext={"document_ir_source_map": {"object_ids": [9]}})
    doc.add("ftb4", "floating_textbox", "同じ文字の枠", part=part, object_id=9)
    doc.add("vml4", "vml_shape", "同じ文字の枠", part=part, object_id=9)
    doc.add("tb5", "textbox", "浮動だけの枠", part=part, loc_ext={"document_ir_source_map": {"object_ids": [10]}})
    doc.add("ftb5", "floating_textbox", "浮動だけの枠", part=part, object_id=10)
    doc.add("tb6", "textbox", "IDの無い枠", part=part)
    for name in ("tb7", "tb8"):
        doc.add(name, "textbox", "取り合う枠", part=part, loc_ext={"document_ir_source_map": {"object_ids": [40]}})
    doc.add("ftb7", "floating_textbox", "取り合う枠", part=part, object_id=40)


def _case_docx_objects() -> dict:
    """Word の textbox の束ね・長い段落の分割（括りをまたぐ）・画像・画像塗り・OLE・関係・非表示と削除履歴。"""
    doc = _Doc("docx", "render-golden:docx_objects")
    part = "word/document.xml"
    doc.add("hd1", "heading", "運用手順", part=part, ext={"level": 1})
    doc.add("p1", "paragraph", "この手順書は架空のサンプルです。処理番号 JOB-0042 を月初に実行する。", part=part)
    doc.add("p2", "paragraph", _bracketed_long("段落", 2600, "非表示"), part=part)
    doc.add("p3", "paragraph", "【非表示・取り消し線：" + _prose(1300, "廃止") + "】", part=part)
    for i, text in enumerate(_bracket_edges(), start=4):
        doc.add(f"p{i}", "paragraph", text, part=part)
    _docx_textboxes(doc, part)
    doc.add("pic1", "picture", part=part, object_id=11, pixel=True,
            ext={"name": "画面イメージ", "asset_sha256": _sha("pic1"), "media_part": "word/media/image1.png"})
    doc.add("pic2", "picture", part=part, object_id=12, pixel=True, ext={"asset_sha256": _sha("pic2")})
    doc.add("pic3", "picture", part=part, object_id=13, pixel=True, ext={"name": "参照の無い画像"})
    doc.add("fill1", "shape", "塗りのある枠", part=part, object_id=14, ext={
        "name": "背景の枠", "assets": [
            {"asset_role": "shape_fill", "asset_sha256": _sha("fill1a"), "media_part": "word/media/image2.jpeg",
             "relationship_id": "rId7", "pixel_size": [32, 24]},
            {"asset_role": "shape_fill", "asset_sha256": _sha("fill1b"), "asset_extension": ".emf", "vml_element": "fill"},
            {"asset_role": "other", "asset_sha256": _sha("fill1c")}, "壊れた値"]})
    doc.add("fill2", "vml_shape", None, part=part, object_id=15,
            ext={"asset_role": "shape_fill", "asset_sha256": _sha("fill2"), "asset_extension": "png"})
    doc.add("ole1", "ole_object", None, part=part, object_id=16, ext={"prog_id": "Excel.Sheet.12"})
    doc.add("hid1", "hidden_text", "隠した注意書き", part=part, visibility="hidden")
    doc.add("del1", "deleted_text", "削除した手順", part=part, lifecycle="deleted")
    doc.add("strike1", "strike_text", "取り消した記述", part=part)
    long_name = doc.add("long1", "paragraph", _prose(2100, "対象"), part=part)
    src = doc.add("rel1", "shape", "前面の図形", part=part, object_id=21, ext={"alpha": 0})
    tgt = doc.add("rel2", "shape", "背面の図形", part=part, object_id=22, ext={"name": "背面の" + "長い名前" * 12})
    nameless = doc.add("rel3", "shape", None, part=part, object_id=23, ext={"name": "名" * 2100})
    empty = doc.add("rel4", "connector", None, part=part, object_id=24, ext={"name": "矢印"})
    doc.relate("r1", "overlaps", src, tgt)
    doc.relate("r2", "overlaps", tgt, src)
    doc.relate("r3", "connects_to", src, long_name)
    doc.relate("r4", "covered_by", tgt, src)
    doc.relate("r5", "painted_after", src, nameless)
    doc.relate("r6", "covers", src, tgt, {"basis": "ooxml_anchor"})
    doc.relate("r7", "covers", src, tgt, {"basis": "geometry", "occlusion": "confirmed", "fill": "opaque"})
    doc.relate("r8", "connects_to", empty, tgt, {"direction": "endpoint_order_only", "ends": "both",
                                                   "connector_element_id": empty})
    doc.relate("r9", "connects_to", src, empty, {"direction": "endpoint_order_only"})
    return {"ir": doc.ir(), "source_name": "設計/運用手順書.docx"}


def _case_docx_long_relation() -> dict:
    """関係の文と状態の行を持つ長い段落の分割（先頭の片だけに付く尾と、全片に付く尾が分かれる）。"""
    doc = _Doc("docx", "render-golden:docx_long_relation")
    part = "word/document.xml"
    long_src = doc.add("lr1", "paragraph", _prose(2600, "移行"), part=part, visibility="hidden")
    tgt = doc.add("lr2", "shape", "注記の枠", part=part, object_id=31)
    doc.relate("lr", "connects_to", long_src, tgt)
    return {"ir": doc.ir(), "source_name": "設計/移行手順書.docx"}


def _case_pptx_aliases() -> dict:
    """PowerPoint の Document IR の図形と原本の図形の束ね（図形・group の子・ID が重なり束ねない）とコネクタ。"""
    doc = _Doc("pptx", "render-golden:pptx_aliases")
    part = "ppt/slides/slide1.xml"
    slide = doc.add("s1", "slide", part=part, slide=1, object_id="slide:1")
    adapter = {"origin": "document-ir-v2-adapter"}

    def adapted(name: str, value: str, shape_id: int) -> None:
        doc.add(name, "shape", value, part=part, slide=1, ext=adapter,
                loc_ext={"document_ir_source_map": {"shape_id": shape_id}})

    doc.add("n3", "shape", "受付", part=part, parent=slide, slide=1, object_id=3, ext={"name": "受付の箱"})
    adapted("a3", "受付", 3)
    group = doc.add("g7", "group", part=part, parent=slide, slide=1, object_id=7)
    doc.add("g7c1", "shape", "審査", part=part, parent=group, slide=1, object_id=71)
    doc.add("g7c2", "shape", "承認", part=part, parent=group, slide=1, object_id=72)
    adapted("a7", "審査 承認", 7)
    empty_group = doc.add("g8", "group", part=part, parent=slide, slide=1, object_id=8)
    doc.add("g8c1", "group", part=part, parent=empty_group, slide=1, object_id=81)
    adapted("a8", "空の束", 8)
    doc.add("n9a", "shape", "重複A", part=part, parent=slide, slide=1, object_id=9)
    doc.add("n9b", "shape", "重複B", part=part, parent=slide, slide=1, object_id=9)
    adapted("a9", "重複", 9)
    adapted("a10", "相手の無い図形", 10)
    doc.add("a11", "shape", "スライドの無い図形", part=part, ext=adapter,
            loc_ext={"document_ir_source_map": {"shape_id": 3}})
    conn = doc.add("c1", "connector", None, part=part, parent=slide, slide=1, object_id=20, ext={"name": "矢印 1"})
    start = doc.add("n21", "shape", "申込", part=part, parent=slide, slide=1, object_id=21)
    end = doc.add("n22", "shape", "完了", part=part, parent=slide, slide=1, object_id=22)
    doc.relate("cx1", "connects_to", start, end, {"direction": "endpoint_order_only", "ends": "both",
                                                    "connector_element_id": conn, "basis": "ooxml_connector"})
    doc.add("notes1", "notes", "発表者用の補足", part="ppt/notesSlides/notesSlide1.xml", slide=1)
    return {"ir": doc.ir(), "source_name": "月次説明.pptx"}


def _case_pdf_aliases() -> dict:
    """PDF の集約テキストの抑止・テキスト層の無いページの画像・長い行・文書の題名。"""
    doc = _Doc("pdf", "render-golden:pdf_aliases")
    doc.add("pg1", "page", part="page:1", page=1, bbox=[0, 0, 595, 842],
            ext={"document_info_title": "月次バッチ運用メモ"})
    doc.add("pg2", "page", part="page:2", page=2, bbox=[0, 0, 595, 842])
    table = doc.add("tbl1", "table", part="page:1", page=1, object_id="table:1", bbox=[50, 300, 545, 340])
    doc.add("pc2", "cell", "確定", part="page:1", page=1, parent=table, cell_range="A2", bbox=[50, 300, 300, 320],
            loc_ext={"row": 2, "column": 1})
    doc.add("pc1", "cell", "区分", part="page:1", page=1, parent=table, cell_range="A1", bbox=[50, 320, 300, 340],
            loc_ext={"row": 1, "column": 1})
    lines = ["月次バッチ運用メモ", "文書番号 DOC-0042", "処理番号 JOB-0042 は月初の営業日に実行する。",
             "エラー番号 ERR-1001 が出たら再実行する。"]
    for i, text in enumerate(lines, start=1):
        doc.add(f"pt{i}", "positioned_text", text, part="page:1", page=1, bbox=[50, 800 - i * 20, 545, 812 - i * 20])
    doc.add("pt9", "positioned_text", "月次バッチ運用メモの補足 " + _prose(1500, "長い行"), part="page:1", page=1,
            bbox=[50, 500, 545, 512])
    front = doc.add("pt10", "positioned_text", "前面の注記", part="page:1", page=1, bbox=[50, 450, 200, 462],
                    object_id="t10")
    back = doc.add("pt11", "positioned_text", "背面の注記", part="page:1", page=1, bbox=[50, 450, 200, 462])
    doc.relate("pc", "covers", front, back, {"basis": "geometry", "occlusion": "undetermined", "fill": "unknown"})
    doc.add("agg1", "text_object", "\n".join(lines), part="page:1", page=1, ext={"aggregate": True})
    doc.add("img2", "image_xobject", part="page:2", page=2, object_id="Im1", pixel=True,
            ext={"asset_sha256": _sha("img2"), "asset_extension": ".png", "image_name": "Im1"})
    return {"ir": doc.ir(), "source_name": "運用メモ.pdf"}


def _case_coverage_notices() -> dict:
    """未対応・失敗の通知（理由の種類ごとの文）と、通知にしない coverage。"""
    doc = _Doc("xlsx", "render-golden:coverage_notices")
    _sheet, table = _xlsx_sheet(doc, "一覧", 1)
    doc.cell("h1", "項目", sheet="一覧", row=1, column=1, parent=table)
    doc.cell("v1", "値", sheet="一覧", row=2, column=1, parent=table)
    doc.notice("worksheet", "unsupported", "structured", "cell_count_exceeded",
               {"measured_cells": 2500000, "cap_cells": 2000000}, part="xl/worksheets/sheet9.xml")
    doc.notice("worksheet", "unsupported", "structured", "cell_count_exceeded", {"measured_cells": "多数"},
               part="xl/worksheets/sheet10.xml")
    doc.notice("package", "failed", "binary_only", "password_protected", {}, part="EncryptedPackage")
    doc.notice("package", "unsupported", "binary_only", "uncompressed_size_exceeded",
               {"measured_bytes": 900 * 1024 * 1024, "cap_bytes": 512 * 1024 * 1024}, part="xl/media/huge.bin")
    doc.notice("image_reference", "failed", "pixel_only", "asset_binding_failed",
               {"references": [{"relationship_id": "rId3", "relationship_type": "image", "binding_status": "missing",
                                "asset_role": "picture", "target_mode": "", "vml_element": None}, "壊れた値"]},
               part="xl/drawings/drawing1.xml", sheet="一覧")
    doc.notice("image_reference", "unsupported", "pixel_only", "external_image_reference_not_fetched",
               {"references": "壊れた値"}, part="xl/drawings/drawing2.xml")
    doc.notice("embedded_object", "unsupported", "binary_only", "embedded_object_unsupported", {},
               part="xl/embeddings/oleObject1.bin", object_id="ole:1", bbox=[1, 2, 3, 4])
    doc.notice("chart", "failed", "structured", "chart_parse_failed", {}, part="xl/charts/chart1.xml")
    doc.notice("custom_xml", "unsupported", "none", "empty_part", {}, part="customXml/item1.xml")
    doc.notice("package_thumbnail", "intentionally_ignored", "none", "package_preview_thumbnail", {},
               part="docProps/thumbnail.jpeg")
    return {"ir": doc.ir(), "source_name": "大きい一覧.xlsx"}


def _picture_doc(seed: str) -> tuple[_Doc, str, str]:
    doc = _Doc("docx", seed)
    part = "word/document.xml"
    doc.add("hd1", "heading", "画面の説明", part=part)
    doc.add("p1", "paragraph", "前の段落", part=part)
    pic = doc.add("pic1", "picture", part=part, object_id=31, pixel=True,
                  ext={"name": "受付画面", "asset_sha256": _sha(seed + ":pic"), "media_part": "word/media/image1.emf"})
    doc.add("p2", "paragraph", "後の段落", part=part)
    return doc, pic, _sha(seed + ":pic")


def _case_ai_observation() -> dict:
    """AI 観測（採用する観測・信頼度が足りない観測・承認されていない観測）と Markdown の見出し。"""
    from sherpa.ingest import ai_observation
    doc, pic, asset = _picture_doc("render-golden:ai_observation")
    ir = doc.ir()
    observation_set = ai_observation.build(
        ir=ir, provider="paddleocr", model="ocr-small", execution_mode="local", prompt_schema_version="v1",
        preprocessing_profile="p1", raw_response="合計 1,200 円", model_revision="rev-1",
        inputs=[{"input_id": "in1", "target_evidence_id": pic, "asset_sha256": asset, "media_type": "image/png",
                 "pixel_size": [640, 480]}],
        observations=[
            {"input_id": "in1", "kind": "ocr_text", "text": "合計 1,200 円", "confidence": 0.93,
             "pixel_bbox": [10, 20, 200, 40], "use_for_answer": True, "numeric_verified": True,
             "attributes": {"line_id": "0"}},
            {"input_id": "in1", "kind": "ocr_text", "text": "受付番号 R-0001", "confidence": 0.71,
             "use_for_answer": True},
            {"input_id": "in1", "kind": "ocr_text", "text": "読めない文字", "confidence": 0.4},
            {"input_id": "in1", "kind": "summary", "text": "承認前の要約", "confidence": 0.95},
        ])
    return {"ir": ir, "source_name": "画面説明.docx", "observation_set": observation_set}


def _case_figure_texts() -> dict:
    """図（WMF/EMF）の中の文字の record（空の行・空の図・相手の無い要素 ID を含む）。"""
    doc, pic, _asset = _picture_doc("render-golden:figure_texts")
    figure_texts = {pic: [["帳票の見出し", " ", "合計 100"], ["  "], ["第二の図"]], "evidence:missing": [["無視"]]}
    return {"ir": doc.ir(), "source_name": "帳票説明.docx", "figure_texts": figure_texts}


SYNTHETIC: dict[str, Callable[[], dict]] = {
    "xlsx_values": _case_xlsx_values,
    "docx_objects": _case_docx_objects,
    "docx_long_relation": _case_docx_long_relation,
    "pptx_aliases": _case_pptx_aliases,
    "pdf_aliases": _case_pdf_aliases,
    "coverage_notices": _case_coverage_notices,
    "ai_observation": _case_ai_observation,
    "figure_texts": _case_figure_texts,
}


def synthetic_cases() -> list[str]:
    return list(SYNTHETIC)


def case_input(name: str) -> dict:
    """ケースの `render` の引数（`ir` と keyword 引数）。実物は ROOT 相対のパス、合成は `SYNTHETIC` の名前。"""
    if name in SYNTHETIC:
        return SYNTHETIC[name]()
    from sherpa.ingest import evidence
    return {"ir": evidence.extract(ROOT / name), "source_name": name}


def render_case(name: str):
    from sherpa.ingest.rag_render import api
    kwargs = case_input(name)
    ir = kwargs.pop("ir")
    return api.render(ir, **kwargs)
