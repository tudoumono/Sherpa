"""DB の定義にある削除の文の一覧と、許可の一覧。起動の定義の試験と、移行の道具が同じ一覧を使う。
守ること: 許可を足すのは、docs/20-開発ハーネス.md「DB の変更」の条件を全部確かめたときだけ。
"""
from __future__ import annotations

import re

_DESTRUCTIVE = re.compile(
    r"\b(DELETE\s+FROM\s+\w+[^;]*|DROP\s+(?:TABLE|INDEX)\b[^;]*|TRUNCATE\b[^;]*"
    r"|ALTER\s+TABLE\s+\w+\s+DROP\s+(?:COLUMN|CONSTRAINT)\b[^;]*)", re.IGNORECASE)

_UNUSED_SETTING_COLUMNS = (
    "codex_reasoning", "codex_model", "codex_web_search", "openai_model", "ollama_model", "extract_provider",
    "intent_model", "graph_provider", "intent_provider", "embed_provider", "system_prompt", "gemini_model",
    "bedrock_region", "bedrock_model", "sub_profile", "sub_planner", "search_helper", "search_helper_model")
_UNUSED_INGEST_RUN_COLUMNS = ("ingest_source_id", "scan_root", "scope_mapping_overrides", "republished_at")

# (文の頭, 許す理由, 入れた版)
ALLOWED: tuple[tuple[str, str, str], ...] = (
    *((f"ALTER TABLE ingest_runs DROP COLUMN IF EXISTS {c}",
       "取り込みの履歴の使っていない列（旧版も空を入れていた）", "0.20.0") for c in _UNUSED_INGEST_RUN_COLUMNS),
    ("ALTER TABLE ingest_runs DROP CONSTRAINT ingest_runs_status_check",
     "状態の制約を新しい値を含む形に張り替える（行は消さない）", "0.18.2"),
    ("DROP TABLE ingest_workers", "ワーカーの生存の印の表の作り直し（一時的な情報だけ）", "0.20.0"),
    ("DROP TABLE ingest_sources", "使っていない旧の表。行が 0 件のときだけ消す", "0.20.0"),
    ("ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_kb_id_version_name_key",
     "重複を防ぐ制約を新しい索引に替える（行は消さない）", "0.20.0"),
    ("DROP INDEX IF EXISTS name_ledger_world_name", "索引を新しい形に替える（行は消さない）", "0.20.0"),
    ("ALTER TABLE name_ledger_built DROP CONSTRAINT name_ledger_built_pkey",
     "主キーを新しい形に張り替える（行は消さない）", "0.20.0"),
    *((f"ALTER TABLE user_settings DROP COLUMN IF EXISTS {c}",
       "画面に出ず、実行の経路が読まない個人設定の列", "0.14.38") for c in _UNUSED_SETTING_COLUMNS),
    ("ALTER TABLE user_settings DROP COLUMN IF EXISTS gemini_api_key",
     "使わなくなった認証情報（閉じた AI 提供元の個人キー）の削除", "0.20.0"),
    ("ALTER TABLE user_settings DROP COLUMN IF EXISTS bedrock_api_key",
     "使わなくなった認証情報（閉じた AI 提供元の個人キー）の削除", "0.20.0"),
    ("DROP TABLE ocr_jobs", "古い形の OCR の仕事の表の作り直し（作り直せる）", "0.20.0"),
    ("DROP TABLE ocr_documents", "古い形の OCR の反映の表の作り直し（作り直せる）", "0.20.0"),
    ("DELETE FROM ocr_refresh_runs", "OCR の表の作り直しに伴う、展開の回の行（一時的な情報だけ）", "0.20.0"),
    ("ALTER TABLE users DROP CONSTRAINT users_uid_format",
     "利用者の ID の形の制約を正しい定義に張り替える（行は消さない）", "0.1.0"),
    ("DROP TABLE chat_turn_runs CASCADE", "古い形の回答の実行の記録の作り直し（一時的な情報だけ）", "0.20.0"),
    ("DROP TABLE IF EXISTS chat_turn_events", "古い形の回答の実行の記録の作り直し（一時的な情報だけ）", "0.20.0"),
)


def startup_ddl() -> list[str]:
    """起動の後に流れる DB の定義の全部（`_SCHEMA` と、最初の利用時に作る表の定義）。"""
    from . import chat_runs, db, outbox
    return [*db._SCHEMA, *chat_runs._DDL, *outbox._DDL]


def statements(schema) -> list[str]:
    """定義の一覧から、削除の文だけを空白をそろえて取り出す。"""
    return [" ".join(m.group(1).split()) for s in schema for m in _DESTRUCTIVE.finditer(s)]


def not_allowed(schema) -> list[str]:
    """許可の一覧に無い削除の文。"""
    heads = tuple(a[0].lower() for a in ALLOWED)
    return [s for s in statements(schema) if not s.lower().startswith(heads)] if heads else statements(schema)
