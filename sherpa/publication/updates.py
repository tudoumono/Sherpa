"""既存の更新処理を公開中の検索データに限定する。"""
import logging
from contextlib import ExitStack, contextmanager

from fastapi import HTTPException

from sherpa import store

from . import binding, manifest, state

_DELETE_WAIT_MS = 10_000
_GUIDE = "登録フォルダの「検索データの公開」で確認してください。"
_log = logging.getLogger("sherpa")


class RegisterRefused(RuntimeError):
    """割り当てた埋め込み先を使えないため、取り込みを始めずに新規登録を断った。"""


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
        wait_ms = _DELETE_WAIT_MS if op == "delete" else 0
        with binding.exclusive(world, live["slot"], wait_ms=wait_ms), binding.select(world, live):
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
            elif (op == "rebind" or _published(result)) and not _confirmed(world, live):
                state.record_update(world, locked_state=pair)
            return result


def _published(result):
    return isinstance(result, dict) and result.get("status") in {"auto_published", "auto_published_with_flags"}


def _confirmed(world, before):
    """中断した初回の再開で、取り込みの成功と一緒に公開記録も確定済みか（`state.first_update`）。"""
    return before["sig"] is None and state.read(world)["live"]["sig"] is not None


def refuse_deferred_register(system):
    """Infinity の次元は送信しないと測れないため、割り当てがある初回登録では後回しを受け付けない。"""
    from sherpa import embed_infinity
    if embed_infinity.assignment(system):
        raise RegisterRefused("Infinity の埋め込みの次元が未確認のため、初回は通常の取り込みを行ってください。")


def register(world, callback):
    """新規登録の初回取り込みを、割り当て済みの Infinity に固定する。割り当てが無ければ従来の設定で取り込む。"""
    from sherpa import embed_infinity, embedding_choice

    if store.list_worlds_db():
        return callback()  # 競合の拒否は登録処理に任せ、既存の公開状態に触れない
    state.clear(world, unregistered=True)  # 登録の無いフォルダに残った公開状態を引き継がない
    system = store._read_system_settings_fresh()
    if not embed_infinity.assignment(system):
        return callback()
    if embedding_choice.deferred():
        refuse_deferred_register(system)
    live = dict(state.new_slot("A", _measured_settings(world, system)), status="ready")
    try:
        # 公開状態は `store.upsert_world` が登録行と一緒に作り、取り込みの成功と一緒に確定する。それまでは DB に何も残さない
        with (state.locked(world, initialize=False), binding.exclusive(world, live["slot"]),
              binding.select(world, live)):
            return callback()
    except BaseException:
        _discard_unregistered(world)
        raise


def _measured_settings(world, system):
    """許可を確かめ、次元を測った設定を返す。確かめられなければ、他の接続先を使わずに断る。"""
    from sherpa import embed_config, embed_infinity

    from . import models
    settings = models.settings(world)
    if settings["provider"] == embed_infinity.PROVIDER:
        with binding.select(world, state.new_slot("A", settings)):
            config = embed_config.cfg(system_settings=system)
        if config and config.get("dim"):
            return {**settings, "dimensions": config["dim"]}
    raise RegisterRefused("割り当てた Infinity の埋め込みを確認できないため、登録を中止しました。"
                          "「AI接続管理」で接続と動作を確認してください。")


def _discard_unregistered(world):
    """登録が取り消されたときだけ公開状態も消す。行が残る場合は、再開時も同じ接続先を使うために残す。"""
    try:
        if not store.get_world(world):
            state.clear(world, unregistered=True)
    except Exception:
        _log.warning("取り消した登録の公開状態を片付けられませんでした: world=%s", world, exc_info=True)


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
