"""旧版からの移行時の送信確認。管理画面と移行コマンドで同じ判定とトランザクションを使う。"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone

from psycopg.types.json import Json

from . import external_send as es
from .audit import _audit_insert
from .settings import _ENV_SEED_LOCK

APPROVE, KEEP_LOCAL, REVOKE, CONVERT = "approve", "keep_local", "revoke", "convert_simple"
_STATE = {APPROVE: es.APPROVED, KEEP_LOCAL: es.LOCAL, REVOKE: es.PENDING}


class Refused(Exception):
    """確認の条件が変わったか、対象外の操作。"""


def read_review(conn, *, lock: bool = False) -> dict | None:
    row = conn.execute("SELECT value FROM system_settings WHERE key=%s" + (" FOR UPDATE" if lock else ""),
                       (es.KEY,)).fetchone()
    return es.normalize(row["value"] if row["value"] is not None else "broken") if row else None


def raw_review_exists(conn) -> bool:
    return conn.execute("SELECT 1 FROM system_settings WHERE key=%s", (es.KEY,)).fetchone() is not None


def simple_rows(conn, *, lock=False) -> list[dict]:
    """簡易回答を選んでいる利用者（停止中も含む）の今の値。"""
    return conn.execute("SELECT user_id, agent, codex_model_provider FROM user_settings "
                        "WHERE lower(trim(agent))='simple' ORDER BY user_id"
                        + (" FOR UPDATE" if lock else "")).fetchall()


def save_review(conn, value: dict, by: str | None) -> None:
    conn.execute("UPDATE system_settings SET value=%s, updated_at=now(), updated_by=%s WHERE key=%s",
                 (Json(value), by, es.KEY))


def set_user(conn, uid: str, agent: str, provider: str) -> None:
    conn.execute("UPDATE user_settings SET agent=%s, codex_model_provider=%s, updated_at=now() WHERE user_id=%s",
                 (agent, provider, uid))


def read_catalog(conn) -> dict:
    r = conn.execute("SELECT value FROM system_settings WHERE key='model_catalog' FOR UPDATE").fetchone()
    return r["value"] if r and isinstance(r["value"], dict) else {}


def save_catalog(conn, value: dict, by: str) -> None:
    conn.execute("INSERT INTO system_settings (key, value, updated_by) VALUES ('model_catalog', %s, %s) "
                 "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now(), updated_by=EXCLUDED.updated_by",
                 (Json(value), by))


def with_local_model(catalog: dict, model: str) -> dict:
    """「使えるモデル」の Ollama の Codex の欄に、Ollama で答えるモデルの名前を入れる。"""
    cat = copy.deepcopy(catalog) if isinstance(catalog, dict) else {}
    if not isinstance(cat.get("ollama"), dict):
        cat["ollama"] = {}
    cell = cat["ollama"].get("codex") if isinstance(cat["ollama"].get("codex"), dict) else {}
    allowed = [m for m in (cell.get("allowed") or []) if isinstance(m, str)]
    if model not in allowed:
        allowed.append(model)
    cat["ollama"]["codex"] = {**cell, "allowed": allowed, "default": model}
    return cat


def _needs_conversion(review: dict) -> bool:
    if "simple_migrated" in review:
        return review["simple_migrated"] is False
    return not review.get("decided_at") and not review.get("simple_users") and review["state"] == es.PENDING


def _actions(review, count):
    if review.get("broken"):
        return []
    result = []
    if review["routes"]:
        result = [APPROVE, KEEP_LOCAL]
        if review["state"] == es.APPROVED:
            result.append(REVOKE)
    if count and review.get("facts_applied") and es.ROUTE_SIMPLE not in review["routes"]:
        result.append(CONVERT)
    return result


_TARGET_KEYS = (*es._SYSTEM_KEYS, "chat_method_default", "ai_registry", "model_catalog",
                "openai_auth_header", "openai_api_version")


def target_revision(system):
    """送信確認と同じ画面の AI 設定が、同じ送り先を表示しているか照合する。"""
    values = {key: system.get(key) for key in _TARGET_KEYS}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _snapshot(conn, *, lock=False):
    review = read_review(conn, lock=lock)
    if review is None:
        return None, [], {"state": "not_required", "routes": [], "actions": [], "revision": "",
                          "simple_count": 0, "broken": False, "decided_by": None, "decided_at": None}
    captured = simple_rows(conn, lock=lock) if _needs_conversion(review) and not review.get("broken") else []
    rows = conn.execute("SELECT key, value FROM system_settings WHERE key = ANY(%s)", (list(_TARGET_KEYS),))
    targets = target_revision({r["key"]: r["value"] for r in rows})
    material = [review, captured, es.settings_fingerprint(conn), targets]
    revision = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    view = {key: review.get(key) for key in ("state", "routes", "decided_by", "decided_at")}
    view.update(facts_applied=bool(review.get("facts_applied")), actions=_actions(review, len(captured)), revision=revision, broken=bool(review.get("broken")),
                simple_count=len(captured), target_revision=targets)
    return review, captured, view


def preview(conn) -> dict:
    """確認時の表示項目。利用者の一覧や接続先の保存値は含めない。"""
    return _snapshot(conn)[2]


def plan_decision(review: dict, captured: list[dict], decision: str) -> tuple[dict, list]:
    """簡易回答の設定を変換するのは初回の移行だけ。決め直しでは本人の設定に触れない。"""
    new = copy.deepcopy(review)
    new["state"] = _STATE.get(decision, new["state"])
    new.setdefault("simple_users", [])
    new["simple_migrated"] = not _needs_conversion(review)
    convert = decision == CONVERT or (decision in (KEEP_LOCAL, APPROVE) and es.ROUTE_SIMPLE in review["routes"])
    if new["simple_migrated"] or not convert:
        return new, []
    provider = "ollama" if decision == KEEP_LOCAL else ""
    new["simple_migrated"] = True
    new["simple_users"] = [{"user_id": r["user_id"], "before": [r["agent"], r["codex_model_provider"] or ""],
                            "set": ["", provider]} for r in captured]
    return new, [(r["user_id"], "", provider) for r in captured]


def apply_decision(conn, decision: str, by: str, *, model: str | None = None,
                   revision: str | None = None) -> tuple[dict, int]:
    """管理者、対象、確認時点を検査し、決定と監査を同じトランザクションで保存する。"""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ENV_SEED_LOCK,))
    if not conn.execute("SELECT 1 FROM users WHERE uid=%s AND role='admin' AND status='active' FOR SHARE",
                        (by,)).fetchone():
        raise Refused("有効な管理者の ID が必要です。")
    review, captured, view = _snapshot(conn, lock=True)
    if review is None:
        raise Refused("移行時の送信確認は不要です。")
    if revision is not None and revision != view["revision"]:
        raise Refused("設定が変更されました。状態を再取得してから確認してください。")
    if decision not in view["actions"] or (model is not None and decision != KEEP_LOCAL):
        raise Refused("現在の状態ではこの操作はできません。対象の処理と移行状況を確認してください。")
    new, updates = plan_decision(review, captured, decision)
    for uid, agent, provider in updates:
        set_user(conn, uid, agent, provider)
    if decision == KEEP_LOCAL and model:
        cat = read_catalog(conn)
        if "ollama_codex_before" not in new:
            new["ollama_codex_before"] = (cat.get("ollama") or {}).get("codex") if isinstance(cat.get("ollama"), dict) else None
        save_catalog(conn, with_local_model(cat, model), by)
    new["decided_by"], new["decided_at"] = by, datetime.now(timezone.utc).isoformat()
    save_review(conn, new, by)
    _audit_insert(conn, by, "upgrade.external_send_decided", "system_settings", es.KEY,
                  {"action": decision, "previous_state": review["state"], "state": new["state"],
                   "routes": new["routes"], "users_changed": len(updates), "catalog_changed": bool(model)})
    return new, len(updates)
