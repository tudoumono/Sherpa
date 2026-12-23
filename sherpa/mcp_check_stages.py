"""MCP の接続手順と各道具の診断。資料名・引数・応答本文を残さない。"""
from __future__ import annotations

import re

from .original_read import failures

_COMMON = {
    "接続確認": ("MCP への接続", "MCP の窓口から応答がありました。"),
    "制限時間の設定": ("調査の制限時間", "チャットと同じ処理で調査の期限を設定しました。"),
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
    **failures.MESSAGES,
    "derived_unavailable": "原本のパスは確認できましたが、変換済み本文を開けません。公開中の変換データと読み取り権限を確認してください。",
    "invalid_doc": "一覧の取得後、MCP で読み取り対象を確認できませんでした。原本の配置・権限・除外設定を確認してください。破損の有無は未確認です。",
    "clipped_empty": "応答の容量上限で原本の内容が省略されました。",
    "empty_text": "本文の先頭に読める文字がありません。変換結果と原本を確認してください。",
    "read_io_failed": "資料を読み取れません。原本の配置と読み取り権限を確認してください。",
    "read_failed": "読み取りに失敗しました。取り込み状態と読み取り権限を確認してください。",
    "tool_busy": "道具が使用中です。時間をおいて再確認してください。",
    "bad_shape": "応答形式が不正です。MCP の版を確認してください。",
    "paid_embedding_blocked": "有料の埋め込みが許可されていないため実行しませんでした。",
    "embedding_target_changed": "確認中に埋め込みの設定が変わりました。再確認してください。",
}

DOCUMENT_ERRORS = {"document_format", "document_protected", "document_limit",
                   "invalid_doc", "read_io_failed", "read_failed", "derived_unavailable", "empty_text"}
_ERROR_KINDS = DOCUMENT_ERRORS | failures.MESSAGES.keys() | {
    "tool_busy", "bad_shape", "tool_deadline_exceeded", "graph_start_not_found",
    "embedding_target_changed", "paid_embedding_blocked", "graph_unavailable", "neo4j_unavailable",
    "ledger_unavailable", "tool_not_found", "invalid_arguments", "access_denied", "not_found",
}


def kind_of(body) -> str:
    from .original_read import base, guard
    from .parts.read.kb_tools import missing_doc
    err = body.get("error") if isinstance(body, dict) else None
    code = body.get("error_code") if isinstance(body, dict) else None
    if not code:
        if err == missing_doc.INVALID_DOC_MESSAGE:
            return "invalid_doc"
        if err == base._TIME_ERROR["error"]:
            return "tool_deadline_exceeded"
        if err in (base._SIZE_ERROR["error"], guard._UNZIP_SIZE_ERROR["error"]):
            return "document_limit"
        if err == guard._OFFICE_OPEN_ERROR["error"]:
            return "read_unknown"
    for v in (code, err):
        if isinstance(v, str) and v in _ERROR_KINDS:
            return v
    return "other"


def step(label, status, detail):
    return {"label": label, "status": status, "detail": detail}


def call_step(name):
    return step(f"{_TOOLS[name]}（{name}）", "skipped", "前の段階で停止したため実行していません。")


def response(entry, result, name):
    if result.ok and name == "read_doc":
        source = "原本から" if result.body.get("read_source") == "original" else ""
        entry.update(status="ok", detail=f"対象の1件で{source}本文の先頭を確認しました。同じ形式の他の資料は未確認です。")
    elif result.ok:
        entry.update(status="ok", detail="道具から正常な応答を受け取りました。")
    else:
        status = {"paid_embedding_blocked": "skipped", "embedding_target_changed": "incomplete",
                  "clipped_empty": "incomplete"}.get(result.kind, "ng")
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
        row["failed_stage"] = next((s["label"] for s in stages if s["status"] == row["status"]), row["label"])


def read_error(name, args, body):
    fields = {"doc_outline": "headings", "read_doc": "text", "docx_paragraphs": "paragraphs",
              "xlsx_sheets": "sheets", "pptx_slides": "slides", "pdf_pages": "pages"}
    if name not in fields:
        return None
    if not isinstance(body, dict):
        return "bad_shape"
    if (name not in {"read_doc", "doc_outline"} and body.get("byte_clipped")
            and body.get(fields[name]) == [] and not (name == "docx_paragraphs" and body.get("tables"))):
        return "clipped_empty"
    if body.get("doc_id") != args["doc_id"]:
        return "bad_shape"
    value = body.get(fields[name])
    if name == "read_doc":
        if not isinstance(value, str):
            return "bad_shape"
        return None if re.sub(r"(?m)^[0-9]+: ", "", value).strip() else "empty_text"
    return None if isinstance(value, list) else "bad_shape"


def search_failure(body):
    messages = {
        "es_unavailable": "MCP から全文検索を利用できません。接続先と公開時の原本の照合状態を確認してください。",
        "es_query_failed": "全文検索の要求が完了しませんでした。索引の公開先、応答時間と分割された索引の状態を確認してください。",
        "es_query_rejected": "検索要求が拒否されたか、応答を解釈できません。検索権限と索引の形式を確認してください。",
        "graph_reingest_required": "グラフの保存形式が現在のアプリに対応していません。検索データの再構築を確認してください。",
        "graph_unavailable": "MCP からグラフを利用できません。接続先と公開中のグラフを確認してください。",
        **_REASONS,
    }
    for key in ("error_code", "degrade_reason", "error"):
        value = body.get(key)
        if isinstance(value, str) and value in messages:
            return messages[value]
    return "検索に失敗しました。MCP の実行記録と公開中のデータを確認してください。"


_EMBED_NG = {"query_embed_failed": "道具のサーバーから埋め込みの接続先に届かない",
             "embedding_cloud_unavailable": "埋め込みの設定を解決できない（選んだ接続先のキー・接続先・モデルを確認）"}
_EMBED_SKIP = {"embedding_not_configured": "埋め込みは使っていない",
               "vector_feature_mismatch": "索引の埋め込みが今の設定と違う（作り直し待ち）ため流していない"}


def es_issue(body, mode):
    vector = mode == "vector"
    if body.get("error_code"):
        return "ng", search_failure(body)
    reason = body.get("degrade_reason")
    if body.get("source_unavailable") is True:
        operation = "質問の埋め込みと意味の検索" if vector else "キーワード検索"
        return "incomplete", (f"公開時の原本と照合できず、MCP は{operation}を実行していません。"
                              "全文検索の「照合する資料」で公開時の記録を確認してください。")
    if reason in ("es_unavailable", "es_query_failed", "es_query_rejected"):
        return ("incomplete" if vector else "ng"), search_failure(body)
    if vector and isinstance(reason, str):
        if reason in _EMBED_NG:
            return "ng", _EMBED_NG[reason]
        if reason in _EMBED_SKIP:
            return "skipped", _EMBED_SKIP[reason]
    if body.get("deadline_exceeded") or body.get("too_broad"):
        return "incomplete", "対象が多いか制限時間に達したため、検索を終えられませんでした。"
    # キーワードだけの検索では質問の埋め込みを使わない。
    embedding_only = isinstance(reason, str) and (reason in _EMBED_NG or reason in _EMBED_SKIP)
    if body.get("mode_used", mode) != mode or (reason and (vector or not embedding_only)):
        return "incomplete", "指定した検索方式での完了を確認できません。MCP の実行記録を確認してください。"
    if not isinstance(body.get("hits"), list):
        return "incomplete", "検索結果の一覧がありません。MCP の応答形式を確認してください。"
    return None


def es_document(search, sample, body):
    label = "MCP で同じ資料を取得"
    if not sample:
        search["label"] = "MCP のキーワード検索（確認用の語）"
        return step(label, "incomplete", "公開時の原本と照合できないため、同じ資料かどうかは未確認です。")
    if search["status"] != "ok":
        return step(label, "skipped", "照合する資料または検索結果がないため未実施です。")
    if any(isinstance(h, dict) and h.get("doc_id") == sample[0] and isinstance(h.get("text"), str)
           and h["text"].strip() for h in body["hits"]):
        return step(label, "ok", "公開中の索引から選んだ資料の本文を取得しました。")
    return step(label, "incomplete", "検索結果に対象資料の本文がありません。検索順位、原本と索引の対応、除外設定を確認してください。")
