"""動作確認でチャットと同じ資料 ID に対して行う形式別の読み取り。"""

from pathlib import Path


FORMATS = {
    ".xls": ("旧Excel（.xls）", None),
    ".xlsx": ("Excel（.xlsx）", "xlsx_sheets"),
    ".docx": ("Word（.docx）", "docx_paragraphs"),
    ".pptx": ("PowerPoint（.pptx）", "pptx_slides"),
    ".pdf": ("PDF", "pdf_pages"),
}
OFFICE_SUFFIXES = set(FORMATS) | {".doc", ".xlsm", ".ppt"}


def candidate(docs, suffix):
    """一覧の部分一致検索から目的の拡張子だけを選ぶ。"""
    for item in docs:
        path = item.get("rel_path") if isinstance(item, dict) else None
        if isinstance(path, str) and Path(path).suffix.lower() == suffix:
            return path
    return None


def read_requests(tool, path):
    requests = [(tool, {"doc_id": path})] if tool else []
    return [*requests, ("doc_outline", {"doc_id": path}), ("read_doc", {"doc_id": path, "start_line": 1})]
