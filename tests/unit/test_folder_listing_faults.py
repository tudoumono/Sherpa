from pathlib import Path

import pytest
from fastapi import HTTPException

from sherpa.routers.world_admin.listing import _listing


def test_listing_partial_empty_failure_and_recovery(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    assert _listing([other]) == {"entries": []}
    denied = tmp_path / "denied"
    denied.mkdir()
    original = Path.lstat

    def restricted(p):
        if p == denied:
            raise PermissionError()
        return original(p)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", restricted)
        assert _listing([tmp_path]) == {"entries": [{"name": "other", "path": str(other)}], "incomplete": True}
    with monkeypatch.context() as patch:
        def offline(p):
            raise OSError()

        patch.setattr(Path, "iterdir", offline)
        with pytest.raises(HTTPException) as err:
            _listing([tmp_path])
        assert err.value.status_code == 503
    assert len(_listing([tmp_path])["entries"]) == 2
