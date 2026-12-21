"""移行の記録で経路を絞り、管理画面と共通の送信確認を表示・更新する。"""
from __future__ import annotations

from datetime import timedelta

from sherpa.store import external_send as es
from sherpa.store.external_decisions import (  # noqa: F401
    APPROVE, CONVERT, KEEP_LOCAL, REVOKE, Refused, apply_decision, plan_decision, preview,
    raw_review_exists, read_review, save_review, simple_rows, with_local_model,
)

from . import common, send

LIVE_MAX_AGE = timedelta(hours=24)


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


def show(rep: common.Report, conn, facts: dict | None) -> None:
    """経路ごとの、当たる人数・理由・今の状態（書かない）。"""
    review = preview(conn)
    if review["state"] == "not_required":
        rep.put("E-0", common.INFO, "外部への送信の確認", "設定がありません。移行時の確認による制限はありません。")
        return
    rep.put("E-0", common.INFO, "状態", f"{review['state']}・旧の事実の反映 {'済み' if review.get('facts_applied') else 'まだ'}")
    if review["broken"]:
        rep.put("E-1", common.NG, "保存値", "設定が壊れているため、全経路を承認待ちにしています")
        return
    rep.put("E-1", common.INFO, "最終変更", f"{review['decided_at'] or '記録なし'} {review['decided_by'] or ''}")
    rep.put("E-2", common.INFO, "初回移行", f"簡易回答の設定を変換する対象 {review['simple_count']} 人")
    now_in = current_inputs(conn)
    ev = send.evaluate(facts or {}, {}, send.new_facts(facts or {}), now_in)
    for r in es.ROUTES:
        on = r in review["routes"]
        n = ev[r]["users"]
        reason = "旧の事実で当たる" if ev[r]["applies"] else "旧の事実では当たらない"
        rep.put(f"E-{r}", common.ASK if on and review["state"] == es.PENDING else common.INFO, f"経路 {r}",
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
