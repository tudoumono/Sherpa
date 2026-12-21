"""外部への送信の確認（旧の版のデータで初めて起こしたときの承認待ち）の保存の形。
設計: docs/design/settings.md「外部への送信の確認」
守ること: ここは渡された接続だけを使い、DB の定義の変更（`_ensure`）を走らせない（移行の道具が旧の DB へも使う）。
"""
from __future__ import annotations

import hashlib
import json

KEY = "external_send_review"

# 状態: 承認待ち／Ollama で続ける／外部を承認
PENDING, LOCAL, APPROVED = "pending", "local", "approved"
STATES = (PENDING, LOCAL, APPROVED)

# 経路: 簡易回答を選んでいた利用者／AI を選んでいない利用者／個人ファイルだけの質問／外部連携の仕事
ROUTE_SIMPLE, ROUTE_UNSELECTED, ROUTE_PERSONAL_ONLY, ROUTE_JOBS = "simple", "unselected", "personal_only", "jobs"
ROUTES = (ROUTE_SIMPLE, ROUTE_UNSELECTED, ROUTE_PERSONAL_ONLY, ROUTE_JOBS)

# 送り先の判定に関わる全体設定。鍵は有無だけを指紋に入れる。
_SYSTEM_KEYS = ("research_default_provider", "codex_default_model_provider", "cloud_provider",
                "openai_endpoint_kind", "openai_base_url", "ollama_url")


def is_legacy_db(conn) -> bool:
    """旧の版（0.19 系まで）のデータか。利用者の表があり、0.20.0 で足した OCR の表が無いこと。DB の定義を変える前に呼ぶ。"""
    row = conn.execute("SELECT to_regclass('users') IS NOT NULL AS users, "
                       "to_regclass('ocr_documents') IS NOT NULL AS ocr").fetchone()
    return bool(row["users"]) and not row["ocr"]


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (name,)).fetchone()["ok"]


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = %s", (table,)).fetchall()
    return {r["column_name"] for r in rows}


def settings_fingerprint(conn) -> str:
    """送り先の判定に関わる設定（全体の設定・鍵の有無・利用者ごとの AI の選択と接続先）の指紋。値そのものは返さない。
    守ること: 表や列が無い旧の DB でも、文を失敗させない（同じトランザクションの DB の定義の変更を止めない）。無い値は空として扱う。
    """
    rows, has_key, users = [], 0, []
    if _has_table(conn, "system_settings"):
        rows = conn.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s) ORDER BY key",
                            (list(_SYSTEM_KEYS),)).fetchall()
        has_key = conn.execute("SELECT count(*) AS n FROM system_settings WHERE key='openai_api_key' "
                               "AND length(coalesce(value #>> '{}','')) > 0").fetchone()["n"]
    if _has_table(conn, "user_settings"):
        cols = _columns(conn, "user_settings")
        picked = ", ".join(f"coalesce({c},'') AS {alias}" if c in cols else f"'' AS {alias}"
                           for c, alias in (("agent", "agent"), ("codex_model_provider", "provider"),
                                            ("ollama_url", "ollama")))
        users = conn.execute(f"SELECT user_id, {picked} FROM user_settings ORDER BY user_id").fetchall()
    material = [[r["key"], r["value"]] for r in rows], has_key, [list(u.values()) for u in users]
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def audit_head(conn) -> str:
    """監査ログの鎖の最後の値。まだ 1 行も無い・鎖の表が無ければ空文字。"""
    if not _has_table(conn, "audit_chain_head"):
        return ""
    row = conn.execute("SELECT last_hash FROM audit_chain_head WHERE singleton").fetchone()
    return (row["last_hash"] if row else None) or ""


def initial_value(conn) -> dict:
    """承認待ちの初めの値（4 経路とも・控えと対応を照らすための印つき）。DB の定義を変える前に作る。"""
    return {"state": PENDING, "routes": list(ROUTES), "facts_applied": False,
            "origin": {"audit_head": audit_head(conn), "settings": settings_fingerprint(conn)},
            "decided_by": None, "decided_at": None, "simple_users": []}


def _migration_valid(value: dict) -> bool:
    if "simple_migrated" in value and not isinstance(value["simple_migrated"], bool):
        return False
    if value.get("simple_migrated") and "simple_users" not in value:
        return False
    entries = value.get("simple_users", [])
    if not isinstance(entries, list):
        return False
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("user_id"), str) or not item["user_id"]:
            return False
        before = item.get("before")
        if not isinstance(before, list) or len(before) != 2 or not all(isinstance(x, str) for x in before):
            return False
        if not isinstance(item.get("skipped", False), bool):
            return False
        if "set" not in item:
            return False
        if item.get("skipped") and item["set"] is None:
            continue
        if item.get("set") not in (["", ""], ["", "ollama"]):
            return False
    return True


def normalize(value) -> dict | None:
    """保存値を読む。値が無ければ None（確認は要らない）。形・状態・経路の名前のどれかが壊れていれば、4 経路とも承認待ちとして返す。"""
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("state") not in STATES or not isinstance(value.get("routes"), list) \
            or any(r not in ROUTES for r in value["routes"]) or not _migration_valid(value):
        return {"state": PENDING, "routes": list(ROUTES), "facts_applied": False, "broken": True}
    return dict(value)
