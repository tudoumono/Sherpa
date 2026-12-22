"""質問の実行中は検索先を固定する。検証の会話は通常の履歴と共有から外す。"""
from contextlib import contextmanager

from sherpa import store


class CandidateChanged(RuntimeError):
    """検証中の検索データを利用できない。"""


def _standby(info, candidate):
    record = (info or {}).get("standby")
    if not record or record["id"] != candidate or info.get("busy"):
        raise CandidateChanged("検証対象が変更されたか、処理中です。公開管理に戻って確認してください。")
    if record.get("status") != "ready":
        raise CandidateChanged("この検索データは検証できません。")
    return record


@contextmanager
def _candidate(world, candidate):
    from . import binding, state

    record = _standby(state.read(world), candidate)
    with binding.bind(world, record):
        _standby(state.read(world), candidate)
        yield


@contextmanager
def execution(world, candidate=None, uid=None):
    if candidate is not None:
        from sherpa import auth

        if not auth.auth_disabled():
            user = store.get_user(uid) or {}
            if user.get("status") != "active" or user.get("role") != "admin" or user.get("must_change_password"):
                raise CandidateChanged("管理者の権限を確認できません。")
        with _candidate(world, candidate):
            yield
        return
    with live_read(world, initialize=True):
        yield


@contextmanager
def live_read(world, *, initialize=False):
    """通常回答と診断は同じ公開先を使う。診断では旧環境の公開情報を作成しない。"""
    from contextlib import ExitStack
    from . import binding, sources, state

    info = state.read(world)
    if info is None and world and (store.get_world_status_row(world) or {}).get("last_sig"):
        if not initialize:
            with sources.originals_only(world):
                yield None
            return
        info = state.ensure(world)
    if info is None:
        yield None
        return
    with ExitStack() as stack:
        try:
            stack.enter_context(binding.bind(world, info["live"]))
        except binding.PublicationBusy:
            stack.enter_context(sources.originals_only(world))
        else:
            if state.read(world)["live"]["id"] != info["live"]["id"]:
                raise CandidateChanged("検索データが切り替わりました。もう一度質問してください。")
        yield info


def create_validation(uid, world, candidate):
    with store._connect() as conn:
        row = conn.execute(
            "INSERT INTO conversations (user_id, version, title, origin) "
            "VALUES (%s, %s, %s, 'publication') RETURNING id",
            (uid, world, "検索データ検証 " + candidate)).fetchone()
        store._audit_insert(conn, uid, "publication.validation", "conversation", str(row["id"]),
                            detail={"world": world, "candidate": candidate})
    return row["id"]
