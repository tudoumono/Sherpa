"""既存の更新処理を公開中の検索データに限定する。"""
from contextlib import ExitStack, contextmanager

from fastapi import HTTPException

from sherpa import store

from . import binding, manifest, state

_GUIDE = "登録フォルダの「検索データの公開」で確認してください。"


def check(world, op, *, data=None, executing=False):
    data = data or state.read(world)
    if not data:
        return
    live = data["live"]
    if data["busy"] or live["status"] != "ready":
        raise HTTPException(409, "公開処理が未完了です。" + _GUIDE)
    if op in {"delete", "rebind"}:
        if data.get("standby") or live["slot"] != "A":
            raise HTTPException(409, "データAを公開し、待機中のデータを削除してください。" + _GUIDE)
        return
    if op not in {"register", "sync", "refresh", "reconvert", "followup"}:
        raise HTTPException(409, "全体の再構築が必要です。" + _GUIDE)
    if op != "followup" and (data["mode"] == "manual" or executing and state.requires_confirmation(world)):
        raise HTTPException(409, "更新には管理者の確認が必要です。" + _GUIDE)


def run(world, op, callback):
    """キュー受付後の公開変更も反映し、処理終了まで同じ対象を使用する。"""
    if not state.read(world):
        row = store.get_world(world) if op in {"sync", "refresh", "rerun"} else None
        if not row or not row.get("last_sig"):
            return callback()
        state.ensure(world)
    with state.locked(world) as pair:
        _, data = pair
        check(world, op, data=data, executing=True)
        live = data["live"]
        with binding.exclusive(world, live["slot"]), binding.select(world, live):
            if binding.secondary(world):
                from .storage import check_schema
                check_schema(world)
            if op in {"reconvert", "followup"}:
                sig, _, _ = manifest.scan(world, state.files(world, live))
                if sig != live["sig"]:
                    raise HTTPException(409, "先に資料の差分を取り込んでください。" + _GUIDE)
            result = callback()
            if op == "delete" and result:
                state.clear(world, locked_state=pair)
            elif op == "rebind" or (isinstance(result, dict) and result.get("status") in {
                    "auto_published", "auto_published_with_flags"}):
                state.record_update(world, locked_state=pair)
            return result


@contextmanager
def ocr_live():
    """OCR は公開済み資料の処理だけを行い、切り替え中は次の巡回まで待つ。"""
    rows = store.list_worlds_db()
    if len(rows) > 1:
        yield False
        return
    with ExitStack() as stack:
        if rows:
            world = rows[0]["world_id"]
            data = state.read(world)
            if data:
                try:
                    stack.enter_context(binding.bind(world, data["live"]))
                except HTTPException as exc:
                    if exc.status_code != 409:
                        raise
                    yield False
                    return
                latest = state.read(world)
                if not latest or latest["live"]["id"] != data["live"]["id"]:
                    yield False
                    return
        yield True
