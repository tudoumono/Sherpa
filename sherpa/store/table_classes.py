"""DB の全部の表の区分（守る・作り直せる・一時的）。起動の定義の試験と、移行の道具の突き合わせが同じ一覧を使う。
守ること: 表を足したら、ここに区分を足す。迷えば "keep"。
"""
from __future__ import annotations

import re

_CREATE_TABLE = re.compile(r"\bCREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:public\.)?(\w+)", re.IGNORECASE)

KEEP, REBUILDABLE, TRANSIENT = "keep", "rebuildable", "transient"
KINDS = (KEEP, REBUILDABLE, TRANSIENT)

CLASSES: dict[str, str] = {
    # 守る: 利用者・会話・共有・設定・利用実績・監査・登録・個人ファイルの台帳など、作り直せないもの。
    "search_publications": KEEP,
    "search_publication_files": KEEP,
    "users": KEEP,
    "auth_sessions": KEEP,
    "user_settings": KEEP,
    "conversations": KEEP,
    "messages": KEEP,
    "investigation_records": KEEP,
    "ops_investigations": KEEP,
    "conversation_shares": KEEP,
    "conversation_share_invites": KEEP,
    "message_feedback": KEEP,
    "usage_events": KEEP,
    "turn_metrics": KEEP,
    "turn_tool_stats": KEEP,
    "turn_call_stats": KEEP,
    "audit_log": KEEP,
    "audit_chain_head": KEEP,
    "system_settings": KEEP,
    "worlds": KEEP,
    "ingest_runs": KEEP,
    "personal_workspace_files": KEEP,
    "announcements": KEEP,
    "api_keys": KEEP,
    "mcp_keys": KEEP,
    "codex_jobs": KEEP,
    "delivery_outbox": KEEP,
    "depth_quality_runs": KEEP,
    "schema_version": KEEP,
    # 作り直せる: 登録したフォルダの取り込み・OCR の読み直しで、同じものがもう一度できる。
    "documents": REBUILDABLE,
    "name_ledger": REBUILDABLE,
    "name_ledger_built": REBUILDABLE,
    "ingest_replacements": REBUILDABLE,
    "es_mark_sets": REBUILDABLE,
    "es_doc_marks": REBUILDABLE,
    "world_failed_docs": REBUILDABLE,
    "ocr_documents": REBUILDABLE,
    "ocr_result_cache": REBUILDABLE,
    # 一時的: 実行中の仕事の待ち行列・生存の印・実行中の回答の記録。
    "worker_diagnostic": TRANSIENT,
    "ocr_jobs": TRANSIENT,
    "ocr_refresh_runs": TRANSIENT,
    "ingest_workers": TRANSIENT,
    "ocr_worker_heartbeats": TRANSIENT,
    "chat_turn_runs": TRANSIENT,
    "chat_turn_events": TRANSIENT,
    "codex_job_slots": TRANSIENT,
}


def tables(schema) -> set[str]:
    """定義の一覧が作る表の名前。"""
    return {m.group(1).lower() for s in schema for m in _CREATE_TABLE.finditer(s)}


def unclassified(schema) -> list[str]:
    """定義が作る表のうち、区分の無いもの。"""
    return sorted(tables(schema) - set(CLASSES))
