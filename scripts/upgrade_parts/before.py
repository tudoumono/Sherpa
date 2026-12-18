"""上げる前の確かめ: 動いている間の 1 回目（`--live`）と、アプリとワーカーを止めた後の 2 回目。
① 版と DB の形 ② 待ち中・実行中の仕事 ③ 撤去した名前 ④ 外部への送信に変わる経路 ⑤ 大きさと空き ⑥ 突き合わせの基準
守ること: 止めた後の 2 回目は、動いているプロセスが残っていれば記録を作らずに止まる。1 回目の記録が 24 時間より前か、
          設定の指紋・箱・DB が違えば、取り込まずに止まる。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from psycopg import IsolationLevel

from sherpa.store import external_send as es

from . import baseline, basics, common, external, send, sizes
from . import facts as facts_mod


def all_system_settings(conn) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM system_settings").fetchall()}


def live_refusals(live: dict, *, box: str, db_id: str, settings_fp: str, now: datetime) -> list[str]:
    """1 回目の記録を取り込まない理由（空なら取り込む）。"""
    why = []
    if live.get("stopped") is not False or not live.get("live"):
        why.append("動いている間の記録（before --live）ではありません")
    if live.get("box") != box or live.get("db_id") != db_id:
        why.append("別の箱か別の DB の記録です")
    try:
        age = now - datetime.fromisoformat(live.get("created_at", ""))
    except ValueError:
        age = None
    if age is None or age.total_seconds() < 0 or age > external.LIVE_MAX_AGE:
        why.append("1 回目の記録が 24 時間より前です")
    if live.get("settings_fp") != settings_fp:
        why.append("1 回目の記録の後に送り先の設定が変わっています")
    return why


def merge_facts(live: dict, now_facts: dict) -> dict:
    """1 回目の事実（Codex CLI が見えたか）と、今の事実を 1 つにする。認証はどちらかで「ある」ならある。"""
    f = dict(now_facts)
    f["cli"] = live.get("cli")
    if live.get("auth_json") or now_facts.get("auth_json"):
        f["auth_json"] = True
    elif live.get("auth_json") is None:
        f["auth_json"] = None
    return f


def run(rep: common.Report, *, root: Path, env_file: Path, out: Path, live: bool, merge: Path | None,
        service_home: Path | None, classes: dict | None) -> int:
    """上げる前の確かめを流して記録を書く。終了コードを返す。"""
    env = common.load_env(env_file)
    box = common.box_name(root, env)
    print(f"つなぐ箱: {box}")
    now_facts = facts_mod.collect(root, env, env_file.is_file(), service_home, live=live, project=box)
    if now_facts.get("service_home_needed"):
        rep.put("0-0", common.ASK, "Codex のログイン情報", "サービスを別の利用者が動かしています。--service-home <サービスの利用者のホーム> を指定してください（決められないものとして扱います）")
    if not live:
        left = [now_facts.get(k) for k in ("processes", "units", "containers")]
        if any(v is None for v in left):
            rep.put("0-1", common.NG, "動いているアプリとワーカー", "確かめられない（プロセス・常駐・コンテナの一覧を読めない。記録は作りません）")
            return common.EXIT_NG
        if left[0] or left[1]:
            rep.put("0-1", common.NG, "動いているアプリとワーカー",
                    f"プロセス {left[0]}・常駐 {left[1]}（止めてから流してください。記録は作りません）")
        if left[2]:
            rep.put("0-1", common.NG, "OCR のワーカーのコンテナ",
                    "動いています。止めてから流してください（ストアは止めない）: docker stop "
                    + " ".join(now_facts.get("container_names") or []) + "（記録は作りません）")
        if any(left):
            return common.EXIT_NG
        if merge is None:
            raise common.UsageError("止めた後の before には --merge <1 回目の記録> が要ります")
        if classes is None:
            raise common.UsageError("表の区分の一覧（sherpa.store.table_classes）がありません")
    conn = common.connect()
    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    with conn:
        return _with_conn(rep, conn, root=root, env=env, box=box, out=out, live=live, merge=merge,
                          now_facts=now_facts, classes=classes)


def _with_conn(rep, conn, *, root, env, box, out, live, merge, now_facts, classes) -> int:
    now = common.now_utc()
    db_id = common.db_identity(conn)
    fp, head = es.settings_fingerprint(conn), es.audit_head(conn)
    record = {"kind": common.RECORD_KIND, "version": common.RECORD_VERSION, "created_at": now.isoformat(),
              "box": box, "db_id": db_id, "settings_fp": fp, "audit_head": head, "stopped": not live}
    if live:
        record["live"] = {k: now_facts.get(k) for k in ("family", "cli", "auth_json", "sandbox")}
        record["facts"] = dict(record["live"])
    else:
        prev = common.read_record(merge)
        why = live_refusals(prev, box=box, db_id=db_id, settings_fp=fp, now=now)
        if why:
            rep.put("0-2", common.NG, "1 回目の記録", "・".join(why) + "（取り込まずに止まります）")
            return common.EXIT_NG
        record["live"] = prev["live"]
        record["facts"] = merge_facts(prev["live"], now_facts)
    shape = basics.report_shape(rep, root, conn)
    basics.report_operation(rep, root, env, now_facts, conn)
    sys_s = all_system_settings(conn)
    users, admin = send.active_users(conn), send.admin_row(conn)
    record["send_inputs"] = send.inputs(sys_s, users, admin)
    evaluated = send.evaluate(record["facts"], record["send_inputs"], send.new_facts(record["facts"]), record["send_inputs"])
    send.report_items(rep, {**now_facts, **record["facts"]}, sys_s, users, admin, conn, evaluated)
    record["embed"] = basics.report_models(rep, sys_s, env, box, conn)
    record["queues_empty"] = basics.report_queues(rep, conn)
    sizes.report(rep, root, env, box, record)
    record.update(shape)
    record["routes"] = evaluated
    if not live:
        from sherpa.store import destructive_ddl
        users_dir = Path(env["SHERPA_USERS_DIR"]) if env.get("SHERPA_USERS_DIR", "").startswith("/") \
            else root / (env.get("SHERPA_USERS_DIR") or "data/users")
        record["baseline"] = baseline.build(conn, classes, destructive_ddl.startup_ddl(), users_dir)
        a = record["baseline"].get("audit") or {}
        rep.put("7-1", common.OK if a.get("ok", True) else common.NG, "監査ログの鎖",
                "検証が通る" if a.get("ok", True) else f"切れている（{a.get('reason')}）")
        rep.put("7-2", common.INFO, "突き合わせの基準", f"守る表 {len(record['baseline']['tables'])}")
    rep.put("8-1", common.INFO, "記録", "書きました（権限 0600）")
    record["passed"] = not rep.failed()
    record["items"] = rep.as_list()
    common.write_record(out, record)
    return common.EXIT_NG if rep.failed() else common.EXIT_OK
