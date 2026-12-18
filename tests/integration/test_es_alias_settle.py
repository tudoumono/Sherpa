"""ES の別名の付け替えの決着（送った新しい索引の控え・送り直し・`must_exist`）の実 ES・実 DB 検証。

ES・DB が無ければ SKIP。付け替えを送る要求だけ差し替えて落とす（外部境界の障害の再現）。
"""
from __future__ import annotations

import urllib.error

import pytest

from sherpa.es import base, indices
from sherpa import es_publish
from sherpa.store import replace_rows
from tests._replace_row import row_for


@pytest.fixture
def env(tmp_path):
    if not base.available():
        pytest.skip("ES 未起動")
    world = f"alias-settle-{tmp_path.name[-8:]}".lower()
    es_publish.delete_world(world, row=_cleanup_row(world))
    row = _row(world)
    alias = base._index(world)
    old, new = alias + "-g1", alias + "-g2"
    for n in (old, new):
        base._req("PUT", "/" + n, {})
    base._req("POST", "/_aliases", {"actions": [{"add": {"index": old, "alias": alias}}]})
    yield world, row, alias, old, new
    indices._building.pop(world, None)
    es_publish.delete_world(world, row=_cleanup_row(world))
    from sherpa.store import db
    with db._connect() as c:
        c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world=%s", (db._KB_ID, world))


def _row(world):
    try:
        return row_for(world)
    except Exception as e:   # DB に繋がらない
        pytest.skip(f"DB 未接続: {type(e).__name__}")


def _cleanup_row(world):
    from tests._replace_row import offline_row
    return offline_row(world)


def _sent(row):
    return replace_rows.read_row(row.id).old_things.get(es_publish.SENT_KEY)


def _drop_request(monkeypatch, *, applied: bool):
    """付け替えの要求だけ、応答を落とす。`applied` なら実 ES へは届いて効く。"""
    real = base._req

    def req(method, path, body=None, **kw):
        if method == "POST" and path == "/_aliases":
            if applied:
                real(method, path, body, **kw)
            raise TimeoutError("response lost")
        return real(method, path, body, **kw)

    monkeypatch.setattr(base, "_req", req)


def test_unapplied_swap_is_resent_by_the_next_settle(env, monkeypatch):
    world, row, alias, old, new = env
    with monkeypatch.context() as m:
        _drop_request(m, applied=False)
        assert es_publish.activate_index(world, new, row=row) == es_publish.UNKNOWN
    assert _sent(row) == [new] and indices._alias_targets(world) == [old]
    assert es_publish.drop_stale_physicals(world, row=row) is True
    assert sorted(indices._concrete_indices(world)) == [new]
    assert _sent(row) is None


def test_applied_swap_is_not_resent_and_only_old_is_removed(env, monkeypatch):
    world, row, alias, old, new = env
    with monkeypatch.context() as m:
        _drop_request(m, applied=True)
        state = es_publish.activate_index(world, new, row=row)
    assert state == es_publish.ACTIVATED          # 確かめて効いていた
    assert sorted(indices._concrete_indices(world)) == [new] and _sent(row) is None
    # 効いたが決着の前に止まった場合: 控えだけ残った状態から決着を付ける
    replace_rows.note_old(row, world, es_publish.SENT_KEY, [new])
    base._req("PUT", "/" + old, {})
    posts = []
    real = base._req
    monkeypatch.setattr(base, "_req", lambda m_, p, b=None, **kw: (posts.append(p), real(m_, p, b, **kw))[1])
    assert es_publish.drop_stale_physicals(world, row=row) is True
    assert "/_aliases" not in posts
    assert sorted(indices._concrete_indices(world)) == [new] and _sent(row) is None


def test_missing_sent_index_only_clears_the_note(env):
    world, row, alias, old, new = env
    base._req("DELETE", "/" + new)
    replace_rows.note_old(row, world, es_publish.SENT_KEY, [new])
    assert es_publish.drop_stale_physicals(world, row=row) is True
    assert _sent(row) is None and indices._alias_targets(world) == [old] and indices._concrete_indices(world) == [old]


def test_unconfirmed_first_publish_is_dropped_instead_of_resent(env, monkeypatch):
    """別名がどの索引も指していない最初の公開は、送り直さずに控えた索引を消す（消した後は、遅れて届いた元の要求が効かない）。"""
    world, row, alias, old, new = env
    base._req("DELETE", "/" + old)
    with monkeypatch.context() as m:
        _drop_request(m, applied=False)
        assert es_publish.activate_index(world, new, row=row) == es_publish.UNKNOWN
    assert _sent(row) == [new] and indices._alias_targets(world) == []
    assert es_publish.drop_stale_physicals(world, row=row) is True
    assert indices._concrete_indices(world) == [] and _sent(row) is None
    with pytest.raises(urllib.error.HTTPError):
        base._req("POST", "/_aliases", {"actions": es_publish._swap_actions(alias, [], new, drop_concrete=False)})
    assert indices._alias_targets(world) == []


def test_duplicate_swap_request_fails_and_changes_nothing(env):
    world, row, alias, old, new = env
    actions = es_publish._swap_actions(alias, [old], new, drop_concrete=False)
    base._req("POST", "/_aliases", {"actions": actions})
    assert indices._alias_targets(world) == [new]
    with pytest.raises(urllib.error.HTTPError):
        base._req("POST", "/_aliases", {"actions": actions})
    assert indices._alias_targets(world) == [new]
