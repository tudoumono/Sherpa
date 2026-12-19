"""キー権限の入力と影響確認。"""
from itertools import combinations

import pytest
from pydantic import ValidationError

from sherpa.routers.extras.ext_keys import ExtKeyCreateReq, ExtSelfKeyCreateReq
from sherpa.store.key_policy import describe

ALL = ["convert", "search", "doc", "codex"]


@pytest.mark.parametrize("model", [ExtKeyCreateReq, ExtSelfKeyCreateReq])
def test_explicit_permissions(model):
    for invalid in ([], ["admin"], ["search", "unknown"]):
        with pytest.raises(ValidationError):
            model(label="test", permissions=invalid)
    with pytest.raises(ValidationError):
        model(label="test")
    for size in range(1, 5):
        for selection in combinations(ALL, size):
            assert model(label="test", permissions=list(selection)).permissions == list(selection)


def test_confirmation_tracks_revocation_reduction_and_rotation():
    row = dict(id=1, label="test", created_by="user", key_prefix="sample", revision=0,
               permissions=["search", "doc"])
    plan = describe([row], True, ["search"])
    assert plan["affected"][0]["lost"] == ["doc"]
    assert plan["affected"][0]["kept"] == ["search"]
    assert not plan["affected"][0]["revoked"]
    assert describe([row], False, [])["affected"][0]["revoked"]
    rotated = dict(row, revision=1)
    new = dict(row, id=2)
    for rows in ([rotated], [row, new], []):
        assert describe(rows, True, ["search"])["impact_token"] != plan["impact_token"]
    reduced = dict(row, permissions=plan["affected"][0]["kept"])
    assert describe([reduced], True, ALL)["affected"] == []


def test_permission_matrix_for_every_external_route():
    from fastapi import HTTPException

    from sherpa.ext.auth import PERMISSIONS, _access

    for size in range(5):
        for selection in combinations(ALL, size):
            row = dict(id=1, created_by="admin", permissions=selection)
            for route, required in PERMISSIONS.items():
                pending = {"detail": {}}
                if required is None or required in selection:
                    assert _access(row, route, pending)["permissions"] == sorted(selection)
                else:
                    with pytest.raises(HTTPException) as denied:
                        _access(row, route, pending)
                    assert denied.value.status_code == 403
                    assert pending["reason"] == "permission_denied"
