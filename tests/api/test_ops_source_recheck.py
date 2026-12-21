"""動作確認からの再照合は、対象が変わった履歴や記録不足の原本に対して開始しない。"""
import json

import pytest
from test_ext_api import _as_admin, _db, client
from test_publication_management import registered
from test_source_recheck import _guard

from sherpa import connectivity, connectivity_tools, store
from sherpa.es import base
from sherpa.publication import state


@pytest.mark.parametrize("missing", ["access", "sig", "both", "hash", "index"])
def test_records_and_bound_recheck(registered, monkeypatch, missing):  # noqa: F811
    world, root, writes, _ = registered
    data = state.ensure(world)
    live = data["live"]
    calls = _guard(monkeypatch, "other" if missing == "index" else live["sig"])
    read = base._req

    def search(method, path, *args, **kwargs):
        if method == "POST" and path.endswith("/_search"):
            return {"hits": {"total": {"value": 1}, "hits": []}, "_shards": {"failed": 0}, "timed_out": False}
        return read(method, path, *args, **kwargs)

    monkeypatch.setattr(base, "_req", search)
    monkeypatch.setattr(connectivity, "_mcp_world", lambda: world)
    monkeypatch.setattr(connectivity_tools, "run_server_checks",
                        lambda *a, **kw: connectivity_tools.rows_incomplete("資料が未確定", ["tools_es"]))
    if missing in ("sig", "both"):
        live.pop("sig")
    if missing != "sig":
        live.pop("access")
    with store._connect() as c:
        if missing == "hash":
            state._save_files(c, world, live, {"one.txt": state.files(world, live)["one.txt"][:3]})
        state.save(c, data, "admin", "test")
    with _as_admin():
        url = "/admin/ops/checks"
        run = client.post(url, json={"ids": ["mcp.tools_es"]}).json()
        stages = {s["label"]: s["status"] for s in run["results"][0]["stages"]}
        assert stages["原本の識別情報"] == ("incomplete" if missing in ("sig", "both") else "ok")
        assert stages["読み取り条件"] == ("ok" if missing == "sig" else "incomplete")
        assert stages["原本ごとのハッシュ"] == ("incomplete" if missing == "hash" else "ok")
        assert stages["再照合の可否"] == ("ok" if missing == "access" else "incomplete")
        response = client.get(url).json()
        offer = response["source_recheck"]
        assert bool(offer) == (missing == "access")
        assert str(root) not in json.dumps(run) and not writes
        if offer:
            assert offer["world"] == world and offer["run_id"] == run["run_id"]
            assert offer["token"] not in json.dumps(response["history"])
            assert calls
            check = f"/worlds/{world}/source-recheck"
            assert client.post(check, json={"token": offer["token"]}).status_code == 202
            resumed = client.get(url).json()["source_recheck"]
            assert resumed["resume"] and not resumed["can_start"] and resumed["token"] != offer["token"]
            assert client.get(check).json()["verified"] and not writes
            data = state.read(world)
            with store._connect() as c:
                state.save(c, data, "admin", "test")
            assert client.get(url).json()["source_recheck"] is None
            assert client.post(f"/worlds/{world}/source-recheck", json={"token": offer["token"]}).status_code == 409


def test_summary_skips_scan_and_progress_is_scoped(registered):  # noqa: F811
    from sherpa.publication import progress
    world, root, writes, _ = registered
    url = f"/admin/publication/{world}"
    (root / "one.txt").unlink()
    with _as_admin():
        assert client.get(url + "?view=summary").json()["live"] is None
        assert state.read(world) is None
        with progress.track(world, "status:sample"):
            progress.report("原本を確認中", 1234, 5678)
            result = client.get(url + "?view=progress&check=sample").json()["message"]
            assert "1,234 / 5,678 件" in result and "最終更新" in result and "経過" in result
            assert not client.get(url + "?view=progress&check=other").json()["message"]
        assert not client.get(url + "?view=progress&check=sample").json()["message"]
        assert not writes
