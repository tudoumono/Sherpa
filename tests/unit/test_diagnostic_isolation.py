"""診断・設定・履歴の一部の障害が独立した操作へ波及しないことを確かめる。"""
import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from sherpa import health, ops_background, ops_checks, store
from sherpa.ext import common, convert, doc
from sherpa.routers import ops_admin


@pytest.mark.parametrize("value", ["", "bad", "0", "-1", "nan", "inf", "99999999999999999999"])
def test_invalid_limits_reject_only_target_operation(monkeypatch, value):
    monkeypatch.setenv("SHERPA_HEALTH_AI_TIMEOUT", value)
    assert health._ai_timeout() == 8
    monkeypatch.setenv("SHERPA_EXT_DOC_MAX_BYTES", value)
    limit = common.configured_limit("SHERPA_EXT_DOC_MAX_BYTES", 10, 100)
    monkeypatch.setattr(doc, "_DOC_MAX_BYTES", limit)
    with pytest.raises(HTTPException) as error:
        doc.document_version("example", "demo.txt")
    assert error.value.status_code == 503
    request = SimpleNamespace(state=SimpleNamespace())
    file = SimpleNamespace(filename="demo.pdf")
    for name in ("_CONVERT_MAX_BYTES", "_CONVERT_CONCURRENCY"):
        with monkeypatch.context() as patch:
            patch.setattr(convert, name, limit)
            with pytest.raises(HTTPException) as error:
                asyncio.run(convert.ext_convert(request, file, {}))
            assert error.value.status_code == 503
    monkeypatch.setenv("SHERPA_EXT_DOC_MAX_BYTES", "5")
    assert common.configured_limit("SHERPA_EXT_DOC_MAX_BYTES", 10, 100) == 5


def test_partial_health_recovers(monkeypatch):
    release = threading.Event()

    def broken(uid, force):
        raise RuntimeError("private detail")

    monkeypatch.setattr(health, "_cache", {"at": 0, "data": None})
    monkeypatch.setattr(health, "_BASE_DEADLINE", 0.15)
    monkeypatch.setattr(health, "COMPONENTS", [
        ("slow", "slow", "degraded", lambda: release.wait(2), "retry"),
        ("fast", "fast", "down", lambda: None, "retry"),
    ])
    monkeypatch.setattr(health, "ai_snapshot", broken)
    monkeypatch.setattr(health, "search_snapshot", lambda uid, force: [{"id": "search", "ok": True}])
    try:
        report = health.admin_snapshot("admin", force=True)
        assert report["status"] == "degraded" and "private detail" not in str(report)
        assert [r["ok"] for r in report["components"]] == [False, True, True, False, False]
    finally:
        release.set()
    monkeypatch.setattr(health, "ai_snapshot", lambda uid, force: [{"id": "ai", "ok": True}])
    assert all(r["ok"] for r in health.admin_snapshot("admin", force=True)["components"])


@pytest.mark.parametrize("background", [False, True])
def test_check_exception_keeps_independent_results(monkeypatch, background):
    ids = ["api.postgres", "worker.answer", "tools.mmdc"]
    records = []

    def group(path, selected, *args):
        if path == "worker":
            raise OSError("private detail")
        return [{"id": selected[0], "status": "ok"}]

    monkeypatch.setattr(ops_checks, "_group", group)
    monkeypatch.setattr(store, "get_system_settings", lambda: {})
    monkeypatch.setattr(store, "get_system_run_settings", lambda: {})
    monkeypatch.setattr(store, "audit", lambda uid, action, *a, detail, **kw: records.append((action, detail)))
    monkeypatch.setattr(ops_background, "_latest", {})
    if background:
        monkeypatch.setattr(ops_background.ops_stop, "start", lambda name, task, *args: task(*args))
        ops_background.start_checks(ids, False, "admin")
    else:
        ops_checks.run_checks(ids, False, "admin")
    results = dict(records)["admin.ops.result"]["results"]
    assert [r["id"] for r in results] == ids
    assert [r["status"] for r in results] == ["ok", "incomplete", "ok"]
    assert "private detail" not in str(records)
    assert not ops_checks.running.locked()


def test_invalid_record_does_not_hide_other_runs(monkeypatch):
    monkeypatch.setattr(ops_admin, "_current_user", lambda request: {"role": "admin"})
    monkeypatch.setattr(store, "get_system_settings", lambda: {})
    valid = {"run_id": "good", "results": [{"id": "api.postgres", "status": "ok"}]}
    malformed = dict(valid["results"][0], stages=[None])
    saved = [{"detail": {}}, {"detail": {"results": [malformed]}}, {"detail": valid}]
    monkeypatch.setattr(store, "list_audit", lambda **kw: saved)
    response = ops_admin.checks(None)
    assert response["checks"] and response["warning"]
    assert [r["run_id"] for r in response["history"]] == ["good"]
    assert saved[0]["detail"] == {}
    monkeypatch.setattr(ops_background, "_latest", {"system": {"state": "running"}, "disk": None})
    snapshot = ops_background.status()
    assert snapshot["unavailable"] == ["model"] and snapshot["system"]["state"] == "running"
    saved.clear()
    assert ops_background.status() == {"model": None, "system": {"state": "running"}, "disk": None}


def test_audit_or_permission_failure_stops_checks(monkeypatch):
    def refused(*args, **kwargs):
        raise PermissionError()

    calls = []
    monkeypatch.setattr(store, "get_system_settings", lambda: {})
    monkeypatch.setattr(store, "audit", refused)
    monkeypatch.setattr(ops_checks, "_group", lambda *args: calls.append(args))
    with pytest.raises(PermissionError):
        ops_checks.run_checks(["api.postgres"], False, "admin")
    assert not calls and not ops_checks.running.locked()
    monkeypatch.setattr(store, "audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(ops_checks, "_group", refused)
    with pytest.raises(PermissionError):
        ops_checks.run_checks(["api.postgres"], False, "admin")


def test_index_timeout_does_not_block_settings_but_blocks_removal(monkeypatch):
    from sherpa.es import base
    from sherpa.routers.extras import ai_registry

    monkeypatch.setattr(ai_registry.base, "_current_user", lambda req: {"role": "admin", "uid": "demo"})
    monkeypatch.setattr(store, "get_system_settings", lambda **kw: {})
    monkeypatch.setattr(store, "list_worlds_db", lambda: [{"world_id": "example"}])
    monkeypatch.setattr(store, "list_audit", lambda **kw: [])
    monkeypatch.setattr(ai_registry.references, "published_uses", lambda: [])
    calls = []

    def stalled(method, path, body, ndjson, timeout):
        calls.append(timeout)
        raise TimeoutError()

    monkeypatch.setattr(base, "_http", stalled)
    request = SimpleNamespace(headers={"prefer": "return=minimal"})
    result = ai_registry.get_ai(request)
    assert not calls and result["indices"] is None and result["removals"] == {}
    request.headers = {}
    assert ai_registry.get_ai(request)["indices"][0]["unavailable"]
    assert calls == [2]
    with pytest.raises(HTTPException) as error:
        ai_registry._verified_indices({})
    assert error.value.status_code == 503
    monkeypatch.setattr(base, "_http", lambda *args: {})
    with pytest.raises(HTTPException) as error:
        ai_registry._verified_indices({})
    assert error.value.status_code == 503

    def missing(*args):
        import io
        from urllib.error import HTTPError
        raise HTTPError(args[1], 404, "missing", {}, io.BytesIO(b'{"error":{"type":"index_not_found_exception"}}'))

    monkeypatch.setattr(base, "_http", missing)
    assert ai_registry._verified_indices({})[0]["status"] == "索引なし"


def test_admin_and_home_render_available_sections_without_waiting():
    import subprocess
    from pathlib import Path

    script = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = name => require('node:fs').readFileSync(name, 'utf8');
const nodes = {};
const element = id => nodes[id] ||= {addEventListener() {}};
const stalled = Promise.withResolvers();
const root = {isConnected:true, firstElementChild:{append(row){root.indicator=row.innerHTML}}};
const createElement = () => ({setAttribute(){},removeAttribute(){},append(message){this.message=message}});
let timer = false;
const Sherpa = {
  $:element, esc:String, progressHTML:({label})=>label, beginLoading:()=>()=>{}, visibilityInterval:()=>{timer=true},
  async api(method,url,data,opts) {
    assert.equal(opts.timeoutMs,url==='/admin/health'?70000:15000);
    if(url==='/auth/me')return {role:'user'};
    if(url==='/notifications')return {notifications:[]};
    if(url.startsWith('/announcements'))return new Promise(()=>{});
    if(url==='/worlds')return {worlds:[{world_id:'slow'},{world_id:'other'}]};
    if(url==='/worlds/slow/status')return stalled.promise;
    if(url==='/worlds/other/status')return {world_id:'other',label:'Available'};
    if(url==='/admin/health')throw Error();
    throw Error(url);
  }
};
vm.runInNewContext(source('home.js'),{Sherpa,URLSearchParams});
const context = {Sherpa,root,document:{getElementById:element,createElement},window:{},setTimeout(){},
  AdminOps:{measureResources:async()=>({workers:[{label:'Worker',status:'ok'}]})}};
vm.runInNewContext(source('admin.js').replace('init();\\n})();','window.done=dashboard(root);\\n})();'),context);
setImmediate(async()=>{
  assert(timer);
  assert.match(nodes['notif-list'].innerHTML,/通知はありません/);
  assert.match(root.innerHTML,/Available/);
  assert.match(root.innerHTML,/Worker/);
  assert.match(root.innerHTML,/確認中/);
  assert.match(root.indicator,/取り込みを確認/);
  assert.match(root.innerHTML,/サービスの状態を取得できません/);
  stalled.resolve({world_id:'slow',label:'Recovered'});
  await context.window.done;
  assert.match(root.innerHTML,/Recovered/);
});
"""
    subprocess.run(["node", "-e", script], cwd=Path(__file__).resolve().parents[2] / "web", timeout=5, check=True)
