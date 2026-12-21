"""MCP の接続手順と各道具の診断。資料名・引数・応答本文を残さない。"""
from __future__ import annotations

_COMMON = {
    "接続確認": ("MCP への接続", "MCP の窓口から応答がありました。"),
    "鍵の発行": ("確認用の鍵", "確認用の鍵を発行しました。"),
    "initialize": ("初期化", "初期化の応答を受け取りました。"),
    "notifications/initialized": ("初期化の完了通知", "通知が受理されました。"),
    "tools/list": ("道具の一覧", "一覧を取得しました。"),
}
_TOOLS = {
    "list_docs": "資料一覧の取得", "folder_tree": "フォルダ構成の取得", "ripgrep_search": "資料の検索",
    "doc_outline": "見出しの取得", "read_doc": "本文の読み取り", "file_head": "ファイル先頭の読み取り",
    "xlsx_sheets": "表の読み取り", "docx_paragraphs": "段落の読み取り",
    "pptx_slides": "スライドの読み取り", "pdf_pages": "PDF の読み取り",
    "es_search": "意味の検索の呼び出し",
}
_REASONS = {
    "read_failed": "読み取りに失敗しました。取り込み状態と読み取り権限を確認してください。",
    "tool_busy": "道具が使用中です。時間をおいて再確認してください。",
    "tool_deadline_exceeded": "処理が制限時間を超えました。",
    "bad_shape": "応答形式が不正です。MCP の版を確認してください。",
    "paid_embedding_blocked": "有料の埋め込みが許可されていないため実行しませんでした。",
    "embedding_target_changed": "確認中に埋め込みの設定が変わりました。再確認してください。",
}


def step(label, status, detail):
    return {"label": label, "status": status, "detail": detail}


def call_step(name):
    return step(f"{_TOOLS[name]}（{name}）", "skipped", "前の段階で停止したため実行していません。")


def response(entry, result):
    if result.ok:
        entry.update(status="ok", detail="道具から正常な応答を受け取りました。")
    else:
        status = {"paid_embedding_blocked": "skipped", "embedding_target_changed": "incomplete"}.get(result.kind, "ng")
        entry.update(status=status, detail=_REASONS.get(result.kind, "道具がエラーを返しました。MCP の稼働状況を確認してください。"))


def common(stop=None, reason=None, status="incomplete"):
    stages = []
    if stop and stop not in _COMMON:
        stages.append(step(stop, status, reason))
        status = "skipped"
    for key, (label, detail) in _COMMON.items():
        if status == "skipped":
            stages.append(step(label, "skipped", "前の段階で停止したため実行していません。"))
        elif key == stop:
            stages.append(step(label, status, reason))
            status = "skipped"
        else:
            stages.append(step(label, "ok", detail))
    return stages


def complete(row, shared, calls, *, stopped=False):
    stages = [*shared, *calls]
    if row["id"] != "tools_list" and (stopped or not calls):
        stages.append(step(row["label"], "skipped", "実行していません。" if stopped else row["reason"]))
    elif row["status"] != "ok" and not any(s["status"] == row["status"] for s in stages):
        stages.append(step(row["label"], row["status"], row["reason"]))
    row["stages"] = stages
    if row["status"] in ("ng", "incomplete") and not row.get("failed_stage"):
        row["failed_stage"] = next((s["label"] for s in stages if s["status"] in ("ng", "incomplete")), row["label"])
