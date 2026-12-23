"""動作確認でチャットと同じ資料 ID に対して行う形式別の読み取り。"""

from pathlib import Path

from .mcp_check_stages import step


FORMATS = {
    ".xls": ("旧Excel（.xls）", None),
    ".xlsx": ("Excel（.xlsx）", "xlsx_sheets"),
    ".docx": ("Word（.docx）", "docx_paragraphs"),
    ".pptx": ("PowerPoint（.pptx）", "pptx_slides"),
    ".pdf": ("PDF", "pdf_pages"),
}
OFFICE_SUFFIXES = set(FORMATS) | {".doc", ".xlsm", ".ppt"}


def candidates(docs, added, suffix=None):
    """台帳上の場所で実在を確認できない資料は数だけ残し、読み取りには渡さない。"""
    usable = []
    stale = 0
    for item in [*docs, *added]:
        path = item.get("rel_path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path or (suffix and Path(path).suffix.lower() != suffix):
            continue
        if item.get("original_unconfirmed"):
            stale += 1
        else:
            usable.append(item)
    return usable, stale


def original_check(stages, count, available, label=""):
    if not count:
        return
    detail = f"一覧の候補のうち{count}件は台帳の場所で原本を確認できません。"
    detail += "別の候補で読み取りを確認します。" if available else "読み取りは未実施です。"
    stages.append({"label": label + "台帳と原本の照合", "status": "incomplete", "detail": detail})


def read_requests(tool, path):
    requests = [(tool, {"doc_id": path})] if tool else []
    return [*requests, ("doc_outline", {"doc_id": path}), ("read_doc", {"doc_id": path, "start_line": 1})]


def sample_path(docs, *, exclude=None):
    doc = min((d for d in docs if d["rel_path"] != exclude),
              key=lambda d: (d.get("state") != "ready", Path(d["rel_path"]).suffix.lower() in OFFICE_SUFFIXES),
              default=None)
    return doc["rel_path"] if doc else None


def sample_requests(did):
    requests = read_requests(None, did)
    if Path(did).suffix.lower() not in OFFICE_SUFFIXES:
        requests.append(("file_head", {"doc_id": did, "max_bytes": 200}))
    return requests


def select_formats(s, query):
    """一覧の先頭と形式別の追加検索から、原本を試す候補を各1件選ぶ。"""
    selected = []
    calls = []
    incomplete = False
    for suffix, (label, tool) in FORMATS.items():
        if tool and tool not in s.tools:
            s.stages.append(step(label, "skipped", "この形式の原本を読む道具が利用できません。"))
            continue
        choices, stale = candidates(s.docs, s.added_docs, suffix)
        if not choices and s.more_docs:
            filters = {"name_pattern": suffix, "limit": 50}
            if suffix == ".xls":
                filters["doctype"] = "Excel(旧)"
            request = ("list_docs", filters)
            result = query(request, label)
            calls.append(result)
            listed = result[1]
            if not listed.ok:
                continue
            docs = listed.body.get("docs") if isinstance(listed.body, dict) else None
            if not isinstance(docs, list):
                s.stages[-1].update(status="incomplete", detail="候補の一覧を確認できません。")
                incomplete = True
                continue
            extra = listed.body.get("after_ingest")
            choices, missing = candidates(docs, extra if isinstance(extra, list) else [], suffix)
            stale = max(stale, missing)
        original_check(s.stages, stale, choices, label + " ・ ")
        incomplete |= bool(stale)
        if choices:
            selected.append((label, tool, sample_path(choices)))
        elif not stale:
            s.stages.append(step(label, "skipped", "確認した候補にこの形式の資料がないため未確認です。"))
    return selected, calls, incomplete
