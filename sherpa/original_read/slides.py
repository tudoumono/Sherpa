"""PowerPoint（python-pptx）のスライドの読み取り。"""
from __future__ import annotations

from itertools import islice
from typing import Callable

from .. import redact_keys
from . import base, guard, page_spec


# ---- PowerPoint（python-pptx）----

_PPTX_SLIDES_MAX = 20
_PPTX_DEFAULT_PAGES = "1-10"
_PPTX_GROUP_DEPTH_MAX = 8
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
# 文字を読めない種類（画像・埋め込みオブジェクト・動画等）。件数だけ返す
_PPTX_UNREAD_TYPES = frozenset({7, 10, 11, 12, 13, 16, 22, 23, 26})


def _pptx_walk(shapes, slide, apply, texts: list, tables: list, st: dict, depth: int = 0) -> None:
    """shape を出現順に辿り、文字・表・グラフのタイトル・SmartArt の文字を `texts`／`tables` へ積む。グループは再帰する。
    読めない種類（画像・埋め込みオブジェクト等）と、深さ上限を超えたグループは `st["unread"]` に件数を足す。
    """
    for shape in shapes:
        try:
            stype = int(shape.shape_type) if shape.shape_type is not None else None
        except Exception:
            stype = None
        if stype == 6:  # GROUP
            if depth >= _PPTX_GROUP_DEPTH_MAX:
                st["unread"] += 1
            else:
                _pptx_walk(shape.shapes, slide, apply, texts, tables, st, depth + 1)
            continue
        label = None
        if getattr(shape, "has_text_frame", False):
            t = shape.text_frame.text
            if t:
                label = apply(t)
                texts.append(label)
        if st.get("diagram") is not None:
            st["diagram"].slide_shape(slide, st["no"], shape, label, depth)
        if getattr(shape, "has_table", False):
            tables.append([[apply(cell.text) for cell in row.cells] for row in shape.table.rows])
            continue
        if getattr(shape, "has_chart", False):
            try:
                chart = shape.chart
                bits = []
                if chart.has_title and chart.chart_title.has_text_frame:
                    bits.append(chart.chart_title.text_frame.text)
                for plot in chart.plots:
                    for ser in plot.series:
                        if ser.name:
                            bits.append(str(ser.name))
                if bits:
                    texts.append(apply("[グラフ] " + " / ".join(b for b in bits if b)))
            except Exception:
                st["unread"] += 1
            continue
        el = getattr(shape, "_element", None)
        is_diagram = stype == 21
        if not is_diagram and el is not None:  # python-pptx は SmartArt の shape_type を None で返すため、graphicData の uri でも判定する
            try:
                is_diagram = any(isinstance(n.tag, str) and n.tag.endswith("}graphicData")
                                 and "diagram" in (n.get("uri") or "") for n in el.iter())
            except Exception:
                is_diagram = False
        if is_diagram and el is not None:  # DIAGRAM（SmartArt）
            try:
                from lxml import etree
                rid = None
                for n in el.iter():
                    if isinstance(n.tag, str) and n.tag.endswith("}relIds"):
                        rid = n.get("{%s}dm" % _R_NS)
                        break
                words = []
                if rid:
                    root = etree.fromstring(slide.part.related_part(rid).blob)
                    words = [n.text for n in root.iter("{%s}t" % _A_NS) if n.text]
                if words:
                    texts.append(apply("[SmartArt] " + " / ".join(words)))
                else:
                    st["unread"] += 1
            except Exception:
                st["unread"] += 1
            continue
        if stype in _PPTX_UNREAD_TYPES:
            st["unread"] += 1


def pptx_slides(f, pages: str | None = _PPTX_DEFAULT_PAGES,
               clean: Callable[[str], str] | None = None, *, diagram=None) -> dict:
    """スライドのテキスト・表・ノートを返す（1 回 20 枚まで）。グループの中・グラフのタイトルと系列名・SmartArt の文字も `texts` に含め、
    読めない図形（画像・埋め込みオブジェクト等）はスライドごとに `unread_shapes`（件数）で返す。
    ページ指定が既定のまま・省略で残りがあれば `truncated`＋`pages_remaining`、範囲外・不正な指定は `pages_ignored`（有効が 0 ならエラー）。`clean` はテキスト・表・ノートへ適用し、`KeyBlockRedactor(clean)` を
    スライド→shape 順で使い回す。走査は選択範囲の `_KEY_LOOKBACK_PAGES` 枚前から最終スライドまで行い、選択外は出力に残さない。
    """
    err = guard._precheck_office(f)
    if err is not None:
        return err
    try:
        import pptx
        prs = base._cached_load(f, lambda ff: pptx.Presentation(ff))
    except Exception:
        return {"error": "PowerPoint を開けませんでした"}
    try:
        cleaner = redact_keys.KeyBlockRedactor(clean) if clean is not None else None

        def _apply(s: str) -> str:
            return cleaner(s) if cleaner is not None else s

        slides_list = prs.slides
        total = len(slides_list)
        nos, truncated, page_err, page_notes = page_spec._resolve_pages(pages, total, _PPTX_DEFAULT_PAGES, 10, _PPTX_SLIDES_MAX)
        if page_err is not None:
            return {**page_err, **page_notes}
        want = set(nos)
        # 鍵ブロックの状態は選択スライドごとに直前 _KEY_LOOKBACK_PAGES 枚から辿って確定し、出力だけ要求範囲に絞る（`clean` 無しは要求スライドのみ）
        scan_nos = page_spec._scan_pages_with_lookback(nos) if (cleaner is not None and nos) else nos
        out = []
        budget = base._TimeBudget()
        prev_no = None
        scan = set(scan_nos)
        for no, slide in enumerate(islice(slides_list, max(scan, default=0)), 1):
            if no not in scan:
                continue
            if budget.tick(every=1):
                return dict(base._TIME_ERROR)
            if cleaner is not None and prev_no is not None and no != prev_no + 1:
                cleaner = redact_keys.KeyBlockRedactor(clean)  # 離れた区間へ前区間の状態を持ち越さない
            prev_no = no
            texts, tables = [], []
            st = {"unread": 0, "diagram": diagram if no in want else None, "no": no}
            _pptx_walk(slide.shapes, slide, _apply, texts, tables, st)
            notes = None
            if getattr(slide, "has_notes_slide", False):
                notes = _apply(slide.notes_slide.notes_text_frame.text)
            if no in want:
                item = {"no": no, "texts": texts, "tables": tables, "notes": notes}
                if st["unread"]:
                    item["unread_shapes"] = st["unread"]
                out.append(item)
        return {"total": total, "slides": out, "truncated": truncated, **page_notes}
    except Exception:
        return {"error": "PowerPoint の読み取りに失敗しました"}
