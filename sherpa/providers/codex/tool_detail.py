"""思考の流れに出す調査対象と位置。結果の本文や任意の引数は表示しない。"""
import re

from ... import folder_tree, scope
from ...ingest.text_kind import is_sensitive_doc_id
from ...mcp_server import LISTED_DOC_TOOLS, READ_DOC_TOOLS, compare_read_doc_ids


_MARKERS = re.compile(r"<\|/?[A-Za-z_]{1,24}\|>|</?think>")


def _text(value):
    if not isinstance(value, str):
        return ""
    value = " ".join(_MARKERS.sub("", value).split())
    return value if len(value) <= 180 else value[:84] + "…" + value[-90:]


def _number(args, key):
    value = args.get(key)
    return value if type(value) is int and 0 <= value < 10**12 else None


def _describe(target, *parts):
    return "　".join(filter(None, [f"「{target}」" if target else "", *parts])) or "対象の記録なし"


def _document(value, sp):
    if not isinstance(value, str) or not value.strip() or value.startswith(("/", "\\")):
        return ""
    if ".." in value.replace("\\", "/").split("/") or is_sensitive_doc_id(value) or not scope.in_scope(value, sp):
        return ""
    return _text(value)


def _comparison(args, result, sp):
    if not result:
        return "比較する資料の組み合わせ"
    if result.get("status") != "comparable":
        return "比較対象を確定できませんでした"
    pair = [_document(d, sp) for d in compare_read_doc_ids({}, result)]
    if not pair:
        pair = [_document(args.get(k), sp) for k in ("left_doc_id", "right_doc_id")]
    if len(pair) == 2 and all(pair):
        return _describe(" ⇔ ".join(pair))
    return "2件の資料の差分"


def _location(tool, args, private):
    if tool == "read_around" and (line := _number(args, "line")):
        return f"{line}行目の前後"
    if tool in ("read_doc", "personal_read"):
        line = _number(args, "start_line")
        char = _number(args, "start_char") if tool == "read_doc" else None
        if char:
            return f"{line or 1}行目の{char + 1}文字目から"
        if line:
            return f"{line}行目から"
    if tool in ("xlsx_range", "personal_read") and args.get("sheet"):
        if private:
            return "指定したセル範囲"
        return " / ".join(filter(None, [_text(args.get("sheet")), _text(args.get("range"))]))
    if tool in ("docx_paragraphs", "personal_read"):
        parts = []
        start = _number(args, "start")
        if start is not None:
            parts.append(f"{start + 1}段落目から")
        table = _number(args, "table_start")
        row = _number(args, "table_row_start")
        if table is not None or row is not None:
            parts.append(f"表{(table or 0) + 1}から（各表の{(row or 0) + 1}行目から）")
        if parts:
            return "　".join(parts)
    if tool in ("pdf_page_image", "pdf_page_ocr") and (page := _number(args, "page")):
        return f"{page}ページ目"
    if tool in ("pdf_pages", "pdf_thumbnails", "pptx_slides", "personal_read"):
        pages = _text(args.get("pages"))
        if pages and all(c in "0123456789,- " for c in pages):
            label = ("スライド " if tool == "pptx_slides" else "ページ ") + pages
            offset = _number(args, "text_offset")
            if tool != "pptx_slides" and offset:
                label += f"　続き（{offset + 1}文字目から）"
            return label
    return ""


def _listing(tool, args, private, sp):
    prefix = _text(args.get("path_prefix")).strip("/")
    target = ("指定フォルダ" if private else prefix) if prefix else "選択範囲全体"
    if not sp:
        return "共有資料の選択なし"
    if tool == "folder_tree":
        depth = _number(args, "depth")
        return _describe(target, f"最大{folder_tree._clamp_depth(depth)}階層")
    pattern = _text(args.get("name_pattern")) or _text(args.get("query"))
    filters = []
    if pattern:
        filters.append("名前で絞り込み" if private else f"名前に「{pattern}」を含む")
    if kind := _text(args.get("doctype")):
        filters.append("種類で絞り込み" if private else kind)
    state = {"ready": "利用可能", "unreadable": "読み取り不可", "unknown": "未確認"}.get(_text(args.get("state")))
    return _describe(target, *filters, state)


def _search(tool, args, private):
    if tool == "personal_search":
        terms = args.get("terms")
        n = sum(bool(_text(t)) for t in terms) if isinstance(terms, list) else 0
        return _describe("指定した個人ファイル" if args.get("id") else "個人ファイル内", f"検索語{n}件" if n else "")
    if private:
        return "指定した条件で検索（検索語は非表示）"
    keys = {"ripgrep_search": "query", "es_search": "query", "glob_search": "pattern"}
    term = _text(args.get(keys.get(tool, "name")))
    if tool == "glob_search" and not term:
        term = _text(args.get("name_pattern"))
    if tool == "ripgrep_search" and not term:
        term = _text(args.get("pattern"))
    if tool == "graph_resolve" and not term:
        return "指定パスから起点を確認" if args.get("path") else "起点の記録なし"
    if tool == "es_search" and args.get("exact"):
        exact = args["exact"]
        values = exact if isinstance(exact, list) else [exact]
        ids = "、".join(filter(None, map(_text, values[:3])))
        if ids:
            term = " / ".join(filter(None, [term, "完全一致 " + _text(ids)]))
    prefix = _text(args.get("path_prefix"))
    return _describe(term, f"{prefix} 内" if prefix else "")


def impact_page(args):
    part = {"flow": "流れの候補", "related_documents": "関連資料"}.get(_text(args.get("part")))
    offset = _number(args, "offset")
    if offset:
        return f"{part or '影響先'}の続き（{offset + 1}件目から）"
    return part or ""


def describe(tool, args, sp, *, private=False, comparison=None):
    """許可された道具ごとに、指定された範囲と続きを示す。"""
    if tool == "graph_impact":
        return impact_page(args) or "指定した起点から影響先を確認"
    if tool == "compare_documents":
        return _comparison(args, comparison, sp)
    if tool in READ_DOC_TOOLS or tool in LISTED_DOC_TOOLS or tool == "personal_read":
        doc = "個人ファイル" if tool == "personal_read" else _document(args.get("doc_id"), sp)
        if not doc:
            return "資料名を表示できません"
        location = _location(tool, args, private or tool == "personal_read")
        if tool == "pdf_bookmarks" and (offset := _number(args, "offset")):
            location = f"続き（{offset + 1}件目から）"
        return _describe(doc, location)
    if tool in ("list_docs", "folder_tree"):
        detail = _listing(tool, args, private, sp)
    elif tool in ("ripgrep_search", "es_search", "glob_search", "name_lookup", "graph_neighbors",
                  "graph_resolve", "personal_search"):
        detail = _search(tool, args, private)
    else:
        return "対象の記録なし"
    offset = _number(args, "offset")
    return detail + (f"　続き（{offset + 1}件目から）" if offset else "")
