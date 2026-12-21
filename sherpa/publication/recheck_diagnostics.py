"""動作確認で公開時の記録を点検し、同じ公開先だけに再照合を案内する。"""
from __future__ import annotations

from sherpa import connectivity

from . import manifest, recheck, state


def inspect(world, publication, stages):
    """本文を読み直さず、再照合に必要な記録と既存索引を確認する。"""
    live = publication["live"]

    def step(label, status, detail):
        stages.append(dict(label=label, status=status, detail=detail))

    def record(key, label):
        present = bool(live.get(key))
        step(label, "ok" if present else "incomplete",
             "公開時の記録があります。" if present else f"公開時の{label}がありません。")

    record("sig", "原本の識別情報")
    record("access", "読み取り条件")
    label = "原本ごとのハッシュ"
    try:
        previous = state.files(world, live)
        if not previous:
            raise recheck.Blocked("公開中のデータに対応するファイル明細がありません。")
        recheck.check_hashes(previous)
        step(label, "ok", f"公開時の原本 {len(previous)} 件すべてに記録があります。")
        if not live.get("sig"):
            step("再照合の可否", "incomplete", "移行元の公開記録と取り込み記録を確認してください。")
            return None
        label = "解析設定"
        recheck.check_settings(world, live, previous)
        step(label, "ok", "公開時の設定と一致しました。")
        label = "既存の索引"
        recheck.check_index(world, live)
        step(label, "ok", "索引の識別情報と件数が公開記録に一致しました。")
        label = "再照合の可否"
        if publication["busy"] or live["status"] != "ready":
            raise recheck.Blocked("公開処理が終わってからもう一度確認してください。")
        token = recheck.current_context(world, publication)["token"]
        step(label, "ok", "再照合を実行できます。原本の内容は実行時に確認します。")
        return manifest.digest(token)
    except recheck.Blocked as exc:
        step(label, "incomplete", str(exc))
    except Exception:
        step(label, "incomplete", "記録を確認できません。接続と読み取り権限を確認してください。")
    if label != "再照合の可否":
        if label == "原本ごとのハッシュ":
            _check_restore_records(world, step)
            step("再照合の可否", "incomplete", "移行元の同じ取り込み時点の公開記録とハッシュ付きファイル明細が必要です。"
                 "現在の原本から作ったハッシュだけでは再照合できません。")
        else:
            step("再照合の可否", "incomplete", "再照合を開始できません。移行元の記録と復元先を確認してください。")
    return None


def _check_restore_records(world, step):
    from sherpa import store
    from sherpa.es import indices

    try:
        row = store.get_world_status_row(world, connect_timeout=3, statement_timeout_ms=3000)
        saved = (row or {}).get("last_sig")
        step("取り込み台帳の識別情報", "ok" if saved else "incomplete",
             "記録があります。" if saved else "前回の取り込みの識別情報もありません。移行元の取り込み台帳を確認してください。")
    except Exception:
        saved = None
        step("取り込み台帳の識別情報", "incomplete", "台帳を読み取れません。")
    label = "索引の識別情報"
    try:
        meta, failed = indices._index_meta_read(world)
        sig = (meta or {}).get("content_sig")
        if not failed:
            if not sig:
                step(label, "incomplete", "索引に取り込み時の識別情報がありません。")
            elif saved and saved != sig:
                step(label, "incomplete", "取り込み台帳と索引の識別情報が異なります。復元時点を確認してください。")
            else:
                step(label, "ok", "取り込み台帳と一致します。" if saved else "索引に記録があります。台帳との一致は未確認です。")
            return
    except Exception:
        pass
    step(label, "incomplete", "索引の記録を取得できません。")


def offer(history):
    """履歴には確認用トークンやパスを保存せず、最新の同一対象にだけ操作を付ける。"""
    for run in history:
        if run.get("conditions", {}).get("source") != "system":
            continue
        row = next((r for r in run["results"] if r["id"] == "mcp.tools_es"), None)
        if not row:
            continue
        if not row.get("recheck_ref") or run.get("settings_changed") is not False:
            return None
        try:
            world = connectivity._mcp_world()
            data = state.read(world)
            if not data or data["busy"] or data["live"]["status"] != "ready":
                return None
            token = recheck.current_context(world, data)["token"]
            same = manifest.digest(token) == row["recheck_ref"]
            resume = recheck.matches_job(world, token, row["recheck_ref"])
            if same or resume:
                return dict(world=world, token=token, run_id=run["run_id"], resume=resume, can_start=same)
        except Exception:
            return None
        return None
    return None
