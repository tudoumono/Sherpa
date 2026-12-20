"""原本読取の道具（Office・PDF の読み取り・PDF のページ画像・file_head）。"""
from __future__ import annotations

import time

from .... import grep_tool, image_input, worlds
from . import base, doc_paths, missing_doc, reader_finish


_PDF_PAGE_IMAGE_NEXT = "path を `tools.view_image({path})` で開き、`image(r.image_url)` で見る"


def _render_pdf_page_image(f, world: str, doc_id: str, args: dict) -> dict:
    """`pdf_page_image` の本体。検査済みの原本 `f` の 1 ページを派生領域へ PNG にして、その場所と大きさを返す。`f` はここで閉じる。"""
    from .... import pdf_page_image; from ....original_read import base as original_read_base
    try:
        try:
            page = args.get("page")
            if isinstance(page, str) and page.strip().isdigit():
                page = int(page)
            if isinstance(page, bool) or not isinstance(page, int) or page < 1:
                return {"error": "page は 1 以上の物理ページ番号で指定してください",
                        "error_code": base._READ_INVALID_ARGS_ERROR_CODE}
            region = pdf_page_image.parse_region(args.get("region"))
            dpi, dpi_clamped = pdf_page_image.clamp_dpi(args.get("dpi"))
        except pdf_page_image.RenderError as e:
            return {"error": str(e), "error_code": base._READ_INVALID_ARGS_ERROR_CODE}
        if original_read_base._too_big_fd(f):
            return dict(original_read_base._SIZE_ERROR)
        try:
            r = pdf_page_image.render(f, rag_root=worlds.derived_rag_dir(world), doc_id=doc_id,
                                      page=page, region=region, dpi=dpi)
        except pdf_page_image.RenderError as e:
            return {"error": str(e), "error_code": f"pdf_page_image_{e.code}"}
    finally:
        doc_paths._close_quiet_local(f)
    out = {"doc_id": doc_id, "page": page, "total_pages": r["total_pages"], "printed_page": r["printed_page"],
           "path": r["path"], "width": r["width"], "height": r["height"], "dpi": r["dpi"],
           "rotation": r["rotation"], "region": r["region"], "cache": r["cache"], "size_bytes": r["size_bytes"],
           "next": image_input.pdf_page_image_next(_PDF_PAGE_IMAGE_NEXT)}
    if r["downscaled"]:
        out["downscaled"] = True
    if dpi_clamped:
        out["dpi_clamped"] = True
    return out


def _open_checked_original(doc_id: str, world: str, sp, layer, kinds: frozenset, *, deadline: float | None) -> tuple:
    """Office／PDF の原本を読む道具の入口の確かめ（層・拡張子・秘匿名・範囲・symlink・開いた実体の突き合わせ）をして、検査済みの原本を開く。
    戻り値は `(f, 解決した doc_id, 失敗の結果)`。失敗のとき `f` は None。
    守ること: 原本を読む・描く・記録する処理は、この確かめを通った後にだけ行う。
    """
    # 原本読取ツール（`sherpa/original_read/`）: Office／PDF は常に docs 側扱い。探す対象（層）がソースに限定されたターンでは使わせない（file_head は別分岐で `_safe_original_path` の layer 引数を通す）
    if layer == "code":
        return None, None, {"error": "探す対象がソースに限定されています"}
    resolved = doc_paths._safe_original_path(world, doc_id, sp, kinds=kinds)
    if resolved is None:
        return None, None, missing_doc.invalid_doc_result(world, doc_id, sp, layer, deadline=deadline)
    _root, _resolved_doc_id, _rp, st = resolved
    f, open_err = doc_paths._open_verified_original(_root, _resolved_doc_id, st)  # TOCTOU 再検証
    return f, _resolved_doc_id, open_err


def _run_original_reader(name: str, args: dict, world: str, sp, layer, deadline: float | None,
                         tr_max_bytes: int) -> tuple[dict, set, list, list]:
    """原本読取の道具（xlsx_sheets・xlsx_range・docx_paragraphs・pptx_slides・pdf_pages・pdf_page_image）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    doc_id = str(args.get("doc_id") or "")
    kinds = {"xlsx_sheets": doc_paths._XLSX_KINDS, "xlsx_range": doc_paths._XLSX_KINDS,
             "docx_paragraphs": doc_paths._DOCX_KINDS, "pptx_slides": doc_paths._PPTX_KINDS,
             "pdf_pages": doc_paths._PDF_KINDS, "pdf_page_image": doc_paths._PDF_KINDS}[name]
    f, _resolved_doc_id, open_err = _open_checked_original(doc_id, world, sp, layer, kinds, deadline=deadline)
    if open_err is not None:
        return (open_err, docs, cites, cards)
    if name == "pdf_page_image":
        result = _render_pdf_page_image(f, world, _resolved_doc_id, args)
        if not result.get("error"):
            docs.add(doc_id)
        return (result, docs, cites, cards)
    from ....original_read import base as original_read_base, diagram, xlsx, word, slides, pdf_text
    drawing = None
    with original_read_base.call_deadline(deadline):
        if name in ("xlsx_range", "pptx_slides") and args.get("diagram") is True:
            def hint(image_id, digest):
                return image_input.asset_hint(world, _resolved_doc_id, image_id, digest)
            drawing = diagram.Diagram(hint if image_input.mcp_image_input() else None)
        if name == "xlsx_sheets":
            result = xlsx.xlsx_sheets(f)
        elif name == "xlsx_range":
            sheet = str(args.get("sheet") or "")
            if not sheet:
                doc_paths._close_quiet_local(f)
                return ({"error": "sheet が必要です"}, docs, cites, cards)
            kwargs = {"clean": base._redact, "budget_chars": tr_max_bytes}
            if args.get("range"):
                kwargs["range_a1"] = str(args["range"])
            if args.get("max_rows") is not None:
                kwargs["max_rows"] = args["max_rows"]
            if args.get("max_cols") is not None:
                kwargs["max_cols"] = args["max_cols"]
            result = xlsx.xlsx_range(f, sheet, diagram=drawing, **kwargs)
        elif name == "docx_paragraphs":
            kwargs = {"clean": base._redact}
            if args.get("start") is not None:
                kwargs["start"] = args["start"]
            if args.get("count") is not None:
                kwargs["count"] = args["count"]
            if args.get("table_start") is not None:
                kwargs["table_start"] = args["table_start"]
            if args.get("table_row_start") is not None:
                kwargs["table_row_start"] = args["table_row_start"]
            result = word.docx_paragraphs(f, **kwargs)
        elif name == "pptx_slides":
            kwargs = {"clean": base._redact}
            if args.get("pages"):
                kwargs["pages"] = str(args["pages"])
            result = slides.pptx_slides(f, diagram=drawing, **kwargs)
        else:  # pdf_pages
            kwargs = {"clean": base._redact}
            if args.get("pages"):
                kwargs["pages"] = str(args["pages"])
            if args.get("text_offset") is not None:
                kwargs["text_offset"] = args["text_offset"]
            result = pdf_text.pdf_pages(f, **kwargs)
    if (deadline is not None and time.monotonic() > deadline
            and isinstance(result, dict) and result.get("error") == original_read_base._TIME_ERROR["error"]):
        raise grep_tool.GrepDeadlineExceeded("読み取りがデッドラインを超えました")
    result = base._redact_deep(result)
    if not (isinstance(result, dict) and result.get("error")):
        if drawing is not None:
            result["diagram"] = {"partial": True, "notice": "図は予算内で未確認。範囲を絞って再確認。"}
        result = reader_finish._finish_reader_result(name, result, doc_id, tr_max_bytes)
        if drawing is not None and not result.get("error") and not result.get("byte_clipped"):
            with_diagram = {**result, "diagram": base._redact_deep(drawing.result())}
            if name == "xlsx_range" and drawing.shapes and not result.get("locator"):
                with_diagram.update(doc_id=doc_id, locator=f"{result['sheet']}!{result['range']}")
            if base._result_byte_size(with_diagram) <= tr_max_bytes:
                result = with_diagram
        if not result.get("error"):
            docs.add(doc_id)  # 成功時だけ出典（sources）に載せる
    return (result, docs, cites, cards)

def _run_file_head(args: dict, world: str, sp, layer, tr_max_bytes: int, *, deadline: float | None) -> tuple[dict, set, list, list]:
    """`file_head`（テキストの原本の先頭）を実行し、`run_tool` と同じ 4 つ組を返す。"""
    docs: set = set()
    cites: list = []
    cards: list = []
    doc_id = str(args.get("doc_id") or "")
    resolved = doc_paths._safe_original_path(world, doc_id, sp, kinds=doc_paths._FILE_HEAD_KINDS, layer=layer)
    if resolved is None:
        return (missing_doc.invalid_doc_result(world, doc_id, sp, layer, deadline=deadline), docs, cites, cards)
    _root, _resolved_doc_id, rp, st = resolved
    f, open_err = doc_paths._open_verified_original(_root, _resolved_doc_id, st)  # TOCTOU 再検証
    if open_err is not None:
        return (open_err, docs, cites, cards)
    from .... import corpus_docs; from ....original_read import head
    kwargs = {"clean": base._redact}
    if args.get("max_bytes") is not None:
        kwargs["max_bytes"] = args["max_bytes"]
    result = head.file_head(f, **kwargs)
    if not (isinstance(result, dict) and result.get("error")):
        docs.add(doc_id)
        # file_head も原本読取ツールなので、一部が化けている資料を印なしで黙って返さない
        caution = corpus_docs.encoding_caution_for(rp)
        if caution:
            result["encoding_caution"] = caution
        result = reader_finish._finish_reader_result("file_head", result, doc_id, tr_max_bytes)
    return (result, docs, cites, cards)
