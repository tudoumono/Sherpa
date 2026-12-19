"""未公開データへの質問と共有の境界。"""
import pytest
from test_auth_slice4 import _db, _login, _mk_admin, _mk_user, _sfx  # noqa: F401

from sherpa import store
from sherpa.publication import answers


def test_candidate_not_available_to_regular_users():
    uid = "sample" + _sfx()
    _mk_user(uid, "example")
    client = _login(uid, "example")
    body = {"candidate": "hidden", "message": "test", "world": "v1", "scope_all": True}
    assert client.post("/chat/turns", json=body).status_code == 403
    assert store.list_conversations(uid) == []


def test_validation_never_appears_in_history_or_shares():
    uid, pw = _mk_admin(_sfx())
    client = _login(uid, pw)
    cid = answers.create_validation(uid, "v1", "demo")
    store.add_message(cid, "user", "demo")
    assert not store.owns_conversation(uid, cid)
    assert store.list_conversations(uid) == []
    assert store.get_conversation_for_read(uid, cid) is None
    assert store.search_conversations(uid, "demo") == []
    for sanitize in (True, False):
        result = client.post(f"/conversations/{cid}/shares", json={"invitee_user_ids": [], "sanitize": sanitize})
        assert result.status_code == 403
    body = {"conversation_id": cid, "world": "v1", "message": "continue", "scope_all": True}
    assert client.post("/chat/turns", json=body).status_code == 404


def test_stale_candidate_or_interrupted_build_is_rejected():
    ready = {"id": "test", "status": "ready"}
    for row in (None, {"live": ready}, {"standby": ready, "busy": True},
                {"standby": dict(ready, id="changed")}, {"standby": dict(ready, status="failed")}):
        with pytest.raises(answers.CandidateChanged):
            answers._standby(row, "test")
