"""外部への送信の確認: 経路の表示・旧の事実で当たらない経路を外す・管理者の決定を反映する。
守ること: 書くのは 1 つのトランザクション。監査ログは `_audit_insert`（同じ接続で鎖を延ばす）で書く。
          決め直しは設定に残した一覧を使い、本人が後で変えた設定は上書きしない。利用者の一覧は画面に出さない。
"""
from __future__ import annotations

import copy
from datetime import timedelta

from psycopg.types.json import Json

from sherpa.store import external_send as es

from . import common, send

APPROVE, KEEP_LOCAL, CONVERT = "approve", "keep_local", "convert_simple"
_TARGET = {APPROVE: ("", ""), KEEP_LOCAL: ("", "ollama"), CONVERT: ("", "")}
_STATE = {APPROVE: es.APPROVED, KEEP_LOCAL: es.LOCAL}
LIVE_MAX_AGE = timedelta(hours=24)


class Refused(Exception):
    """決められない・条件が合わないので、何も変えずに止める（終了コード 1）。"""


# ---- DB（小さな問い合わせ）

def read_review(conn, *, lock: bool = False) -> dict | None:
    row = conn.execute("SELECT value FROM system_settings WHERE key=%s" + (" FOR UPDATE" if lock else ""),
                       (es.KEY,)).fetchone()
    return es.normalize(row["value"]) if row else None


def raw_review_exists(conn) -> bool:
    return conn.execute("SELECT 1 FROM system_settings WHERE key=%s", (es.KEY,)).fetchone() is not None


def is_admin(conn, uid: str) -> bool:
    r = conn.execute("SELECT 1 FROM users WHERE uid=%s AND role='admin' AND status='active'", (uid,)).fetchone()
    return r is not None


def simple_rows(conn) -> list[dict]:
    """簡易回答を選んでいる利用者（停止中も含む）の今の値。"""
    return conn.execute("SELECT user_id, agent, codex_model_provider FROM user_settings "
                        "WHERE lower(trim(agent))='simple' ORDER BY user_id").fetchall()


def current_values(conn, uids: list[str], *, lock: bool = False) -> dict:
    rows = conn.execute("SELECT user_id, agent, codex_model_provider FROM user_settings WHERE user_id = ANY(%s) ORDER BY user_id"
                        + (" FOR UPDATE" if lock else ""), (uids,)).fetchall()
    return {r["user_id"]: [r["agent"] or "", r["codex_model_provider"] or ""] for r in rows}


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


# ---- 判定（DB につながない）

def facts_refusals(record: dict, review: dict, *, db_id: str, now) -> list[str]:
    """`--facts` の記録を受け付けない理由（空なら受け付ける）。"""
    why = []
    origin = review.get("origin") or {}
    if record.get("db_id") != db_id:
        why.append("別の環境の記録です（DB の固有の番号が違う）")
    if "audit_head" not in origin or record.get("audit_head") != origin.get("audit_head"):
        why.append("記録の後に使われたか、古い記録です（監査ログの鎖の最後の値が違う）")
    if record.get("settings_fp") != origin.get("settings"):
        why.append("記録の後に送り先の設定が変わっています（設定の指紋が違う）")
    if not record.get("stopped"):
        why.append("アプリとワーカーを止めた後の記録ではありません")
    live = record.get("live") or {}
    if not live:
        why.append("動いている間の記録（before --live）を取り込んでいません")
    if review.get("broken"):
        why.append("設定の値が壊れています")
    return why


def narrow_routes(review: dict, evaluated: dict) -> list[str]:
    """当たらないと決まった経路だけを外した一覧（決められない経路は残す）。"""
    return [r for r in review["routes"] if evaluated.get(r, {}).get("applies", True)]


def plan_decision(review: dict, captured: list[dict], current: dict, decision: str) -> tuple[dict, list]:
    """決定を反映した設定の値と、書き換える利用者（uid, agent, provider）の一覧。
    対象は初めての決定で取った一覧に固定し、本人が後で変えた値は上書きしない。"""
    new = copy.deepcopy(review)
    entries = new.get("simple_users") or []
    if not entries and not new.get("decided_at"):
        entries = [{"user_id": r["user_id"], "before": [r["agent"] or "", r["codex_model_provider"] or ""], "set": None}
                   for r in captured]
    target = list(_TARGET[decision])
    updates = []
    for e in entries:
        cur = current.get(e["user_id"])
        expect = e["set"] if e.get("set") is not None else e["before"]
        if cur is None or (cur != expect and cur != target):
            e["skipped"] = True
            continue
        e.pop("skipped", None)
        if cur != target:
            updates.append((e["user_id"], target[0], target[1]))
        e["set"] = target
    new["simple_users"] = entries
    new["state"] = _STATE.get(decision, new["state"])
    return new, updates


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


# ---- 命令

def show(rep: common.Report, conn, facts: dict | None) -> None:
    """経路ごとの、当たる人数・理由・今の状態（書かない）。"""
    review = read_review(conn)
    if review is None:
        rep.put("E-0", common.INFO, "外部への送信の確認", "設定がありません（新しい環境か、0.20.0 で起こしていない）")
        return
    rep.put("E-0", common.INFO, "状態", f"{review['state']}・旧の事実の反映 {'済み' if review.get('facts_applied') else 'まだ'}")
    now_in = current_inputs(conn)
    ev = send.evaluate(facts or {}, {}, send.new_facts(facts or {}), now_in)
    for r in es.ROUTES:
        on = r in review["routes"]
        n = ev[r]["users"]
        reason = "旧の事実で当たる" if ev[r]["applies"] else "旧の事実では当たらない"
        rep.put(f"E-{r}", common.ASK if on else common.INFO, f"経路 {r}",
                f"{'一覧にある' if on else '一覧に無い'}・{reason}" + ("" if n is None else f"・当たる人 {n}"))


def current_inputs(conn) -> dict:
    """今の DB の、送り先を決める値。"""
    sys_s = send.system_values(conn, list(es._SYSTEM_KEYS) + ["openai_api_key", "research_default_provider"])
    return send.inputs(sys_s, send.active_users(conn), send.admin_row(conn))


def apply_facts(conn, record: dict, *, now, auth_now: bool | None, sandbox_now: bool | None) -> dict:
    """旧の事実で当たらない経路を外す（1 つのトランザクション）。条件が合わなければ `Refused`。
    旧の側は記録に残した値だけで、新の側は今の DB の値と新しい環境の設定で決める。記録に無い値は決められない。"""
    review = read_review(conn, lock=True)
    if review is None:
        raise Refused("外部への送信の確認の設定がありません")
    why = facts_refusals(record, review, db_id=common.db_identity(conn), now=now)
    if why:
        raise Refused("・".join(why))
    old_facts = dict(record.get("facts") or {})
    new_side = send.new_facts(old_facts, auth_json=auth_now, sandbox=sandbox_now, known=True)
    ev = send.evaluate(old_facts, record.get("send_inputs") or {}, new_side, current_inputs(conn))
    new = {**review, "routes": narrow_routes(review, ev), "facts_applied": True,
           "simple_count": len(simple_rows(conn))}
    new.pop("broken", None)
    save_review(conn, new, None)
    from sherpa.store.audit import _audit_insert
    _audit_insert(conn, "system", "upgrade.external_send_facts", "system_settings", es.KEY,
                  {"routes": new["routes"], "removed": sorted(set(review["routes"]) - set(new["routes"]))})
    return new


def apply_decision(conn, decision: str, by: str, *, model: str | None = None) -> tuple[dict, int]:
    """管理者の決定を反映する（1 つのトランザクション）。返り値は（新しい値, 書き換えた人数）。"""
    if not is_admin(conn, by):
        raise Refused("--by の ID が有効な管理者ではありません")
    review = read_review(conn, lock=True)
    if review is None:
        raise Refused("外部への送信の確認の設定がありません")
    if decision == CONVERT and (es.ROUTE_SIMPLE in review["routes"] or not review.get("facts_applied")):
        raise Refused("簡易回答の経路が残っています（--approve-cloud か --keep-local で決めてください）")
    uids = [e["user_id"] for e in review.get("simple_users") or []]
    captured = simple_rows(conn) if not uids and not review.get("decided_at") else []
    uids = uids or [r["user_id"] for r in captured]
    current = current_values(conn, uids, lock=True)
    new, updates = plan_decision(review, captured, current, decision)
    for uid, agent, provider in updates:
        set_user(conn, uid, agent, provider)
    if decision == KEEP_LOCAL:
        cat = read_catalog(conn)
        if "ollama_codex_before" not in new:
            new["ollama_codex_before"] = (cat.get("ollama") or {}).get("codex") if isinstance(cat.get("ollama"), dict) else None
        save_catalog(conn, with_local_model(cat, model or ""), by)
    new["decided_by"], new["decided_at"] = by, common.now_utc().isoformat()
    new.pop("broken", None)
    save_review(conn, new, by)
    from sherpa.store.audit import _audit_insert
    _audit_insert(conn, by, "upgrade.external_send_decided", "system_settings", es.KEY,
                  {"state": new["state"], "routes": new["routes"], "users_changed": len(updates),
                   "users_skipped": sum(1 for e in new["simple_users"] if e.get("skipped"))})
    return new, len(updates)
