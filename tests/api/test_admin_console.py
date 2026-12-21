"""管理画面の調査・CSV・回答履歴を実際の DB で確認する。"""
import csv
import io
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from sherpa import ops_assistant, store
from sherpa.api import app
from sherpa.routers import ops_investigations as inv


def login(factory, role):
    uid = factory("secure"+uuid4().hex[:12], "Fiction!2040", role=role)
    client = TestClient(app)
    assert client.post("/auth/login", json={"username":uid,"password":"Fiction!2040"}).status_code == 200
    return client, uid


def test_no_access(user_factory):
    c, _ = login(user_factory, "user")
    for path in ["answers", "investigations", "investigations/1", "ops/resources", "ops/checks", "ai"]:
        assert c.get("/admin/"+path).status_code == 403, path
    assert c.post("/admin/investigations",json={"question":"test","target":"x"*64}).status_code == 403


def test_sharing_and_scope(user_factory,monkeypatch):
    c, uid = login(user_factory,"admin")
    peer, other = login(user_factory,"admin")
    target = {"target":"d"*64,"host":"example.invalid","kind":"ollama","model":"demo"}
    monkeypatch.setattr(inv,"_config",lambda: ({},target))
    calls = []
    def fake(_settings,_target,payload):
        calls.append(payload)
        return {"answer":"結果","checks":["worker.ocr","not.allowed"]}
    monkeypatch.setattr(ops_assistant,"ask",fake)
    base="/admin/investigations"
    request={"question":"調査"+uid,"target":target["target"]}
    r=c.post(base,json=request)
    assert r.status_code==200,r.text
    path=base+"/"+str(r.json()["id"])
    first=peer.get(path).json()
    assert first["creator"]==uid and first["turns"][1]["checks"]==["worker.ocr"]
    assert peer.get(base,params={"q":uid,"participant":uid}).json()["items"][0]["id"]==first["id"]
    assert peer.get(base,params={"q":uid.upper()}).json()["items"][0]["excerpt"]=="調査"+uid
    assert peer.patch(path,json={"title":"変更","revision":1}).status_code==200
    body={**request,"investigation":first["id"],"revision":1}
    assert c.post(base,json=body).status_code==409
    body["revision"]=2
    assert c.post(base,json={**body,"target":"y"*64}).status_code==409
    assert c.post(base,json={**body,"checks":["api.unknown"]}).status_code==422
    assert len(calls)==1
    monkeypatch.setattr(inv.ops_checks,"run_checks",lambda *args:{"run_id":"op1","results":[{"id":"worker.ocr","status":"ok"}]})
    r=c.post(base,json={**body,"checks":["worker.ocr"]})
    assert r.status_code==200,r.text
    assert calls[-1]["check_result"]["run_id"]=="op1"
    assert set(peer.get(path).json()["participants"])=={uid,other}


def test_answers_excludes_personal(user_factory):
    c, uid=login(user_factory,"admin")
    for personal in (True,False):
        conv=store.create_conversation(user_id=uid,world="v1")
        store.add_message(conv["id"],"user","private" if personal else "public",personal=personal)
        store.add_message(conv["id"],"assistant","結果",lens="qa",personal=personal,
                          answer={"lens":"qa","headline":"結果","sources":[],"usage":{"provider":"openai"}})
    url="/admin/answers?user="+uid
    result=c.get(url)
    assert result.status_code==200,result.text
    assert [r["question"] for r in result.json()["items"]]==["public"]
    for kind in ("csv","jsonl"):
        r=c.get(url+"&fmt="+kind)
        assert r.status_code==200 and "public" in r.text and "private" not in r.text
    assert c.get(url+"&query=private").json()["items"]==[]
    assert c.get(url+"&sort=bad").status_code==422
    assert inv._usage({"user":uid})["amount"] is None


def test_csv_changes_only_selected(user_factory):
    c,_=login(user_factory,"admin")
    one=user_factory("user"+uuid4().hex[:12],"Fiction!2040")
    two=user_factory("user"+uuid4().hex[:12],"Fiction!2040")
    data=f"uid,display_name,email,role,password\n{one},First,,user,\n{two},Second,,user,\n"
    files={"file":("users.csv",data.encode(),"text/csv")}
    url="/admin/users/import"
    res=c.post(url,files=files,data={"mode":"preview"})
    assert res.status_code==200,res.text
    form={"revision":res.json()["revision"],"mode":"apply","selected":one}
    r=c.post(url,files=files,data=form)
    assert r.status_code==200,r.text
    assert store.get_user_by_uid(one)["display_name"]=="First"
    assert store.get_user_by_uid(two)["display_name"]==two
    assert c.post(url,files=files,data=form).status_code==422


def test_answer_incidents_exclude_stops_private_and_deleted_and_show_only_tool_counts(user_factory):
    c, uid = login(user_factory, "admin")
    ids = {}
    for case in ("error", "stop", "stopped_old", "private", "deleted", "recovered"):
        conv = store.create_conversation(user_id=uid, world="v1")
        store.add_message(conv["id"], "user", case, personal=case == "private")
        answer = {
            "stop_kind": {"stop": "stopped_by_user", "recovered": "completed"}.get(case, "timeout"),
            "completion": {"stopped_old": "stopped", "recovered": "complete"}.get(case, "failed"),
            "usage": {"provider": "openai", "model": "sample"},
            "call_stats": {"v": 1, "opened": 1, "tools": [
                {"tool": "es_search", "calls": 1, "found": 3, "errors": 0, "arguments": "hidden-query"},
                {"tool": "read_doc", "calls": 1, "errors": 1}]},
            "activity": {"v": 1, "agents": [{"role": "parent", "tools": {
                "view_image": {"calls": 2}, "hidden-tool-name": {"calls": 1}}}]},
        }
        ids[case] = store.add_message(conv["id"], "assistant", "回答", lens="qa", answer=answer)["id"]
        if case == "deleted":
            assert store.delete_conversation(conv["id"], user_id=uid)
    conv = store.create_conversation(user_id=uid, world="v1")
    question = store.add_message(conv["id"], "user", "停止した質問")
    store.audit(uid, "chat.turn", "conversation", f"conv:{conv['id']}",
                detail={"message_id_user": question["id"], "message_id_assistant": None, "stopped": True, "personal": False})
    for case in ("private", "deleted"):
        hidden = c.get(f"/admin/answers?fmt=route&query=A-{ids[case]}")
        assert hidden.status_code == 200 and set(hidden.json()) == {"error"}
    stop_url = "/admin/answers?state=stopped_by_user&user=" + uid
    stopped = c.get(stop_url).json()
    assert {r["message_id"] for r in stopped["items"]} == {ids["stop"], ids["stopped_old"]}
    assert [r["question"] for r in stopped["unsaved"]] == ["停止した質問"]
    csv_rows = csv.DictReader(io.StringIO(c.get(stop_url + "&fmt=csv").content.decode("utf-8-sig")))
    jsonl_rows = [json.loads(line) for line in c.get(stop_url + "&fmt=jsonl").text.splitlines()]
    for exported in (stopped["items"], csv_rows, jsonl_rows):
        assert {int(r["message_id"]): r["stop_kind"] for r in exported} == {
            ids["stop"]: "stopped_by_user", ids["stopped_old"]: "stopped_by_user"}
    url = "/admin/answers?state=errors&user=" + uid
    result = c.get(url)
    assert result.status_code == 200, result.text
    rows = result.json()["items"]
    assert [row["message_id"] for row in rows] == [ids["error"]]
    assert "answer" not in rows[0] and "question" not in rows[0]
    detail = c.get(url + "&query=A-" + str(ids["error"]))
    assert detail.status_code == 200, detail.text
    assert "hidden-query" not in detail.text and "hidden-tool-name" not in detail.text
    item = detail.json()["items"][0]
    tools = {t["tool"]: t for t in item["tools"]}
    assert item["opened_docs_count"] == 1 and tools["es_search"]["found"] == 3
    assert tools["read_doc"]["errors"] == 1
    assert tools["view_image"]["calls"] == 2 and tools["view_image"]["errors"] is None
    assert c.get(url + "&query=A-" + str(ids["private"])).json()["items"] == []


def test_usage_retains_unknown_inputs(user_factory):
    _, uid = login(user_factory, "admin")
    conv = store.create_conversation(user_id=uid, world="v1")
    for count in (7, None):
        store.add_message(conv["id"], "user", "確認")
        store.add_message(conv["id"], "assistant", "結果", lens="qa",
                          answer={"lens": "qa", "headline": "結果", "sources": [],
                                  "usage": None if count is None else {"provider": "openai", "model": "sample",
                                            "input_tokens": count, "output_tokens": 2}})
    rows = [r for r in inv._usage({"user": uid})["rows"] if r["kind"] == "chat"]
    assert sum(r["calls"] for r in rows) == 2
    assert sum(r["incomplete_rows"] for r in rows) == 1
    assert sum(r["inputs"] for r in rows if r["inputs"] is not None) == 7


def test_notification_stale_allowlist_does_not_restore_revoked_host(user_factory):
    import json
    client, _ = login(user_factory, "admin")
    peer, _ = login(user_factory, "admin")
    api = "/admin/settings"
    original = client.get(api).json()["webhook_allowlist"]["configured"]
    before = ["notify.example.test:443"]
    try:
        assert client.put(api, json={"webhook_allowlist": before}).status_code == 200
        headers = {"X-Slouch-Webhook-Before": json.dumps(before)}
        assert peer.put(api, json={"webhook_allowlist": None}, headers=headers).status_code == 200
        stale = client.put(api, json={"webhook_allowlist": before+["new.example.test:443"]}, headers=headers)
        assert stale.status_code == 409
        assert not client.get(api).json()["webhook_allowlist"]["effective"]
    finally:
        client.put(api, json={"webhook_allowlist": original})


def test_embedding_lookup_counts_failed_attempts_without_inventing_usage(user_factory):
    from sherpa import metering
    _, uid = login(user_factory, "admin")
    run = int(uuid4().hex[:12], 16)
    first = uuid4().hex
    for token, measured in [(first, {"input_tokens": 19}), (uuid4().hex, None)]:
        metering.record("embed", "openai", "sample", measured, user_id=uid, calls=2,
                        meta={"ingest_run_id": run, "embedding_id": token, "completed": False})
    subset = inv._read({"read": "embedding", "embedding_id": first})
    assert subset["totals"] == {"matched": 1, "measured_input": 19, "unmeasured": 0}
    assert subset["events"][0]["completed"] is False
    assert subset["events"][0]["attempts"] == 2
    combined = inv._read({"read": "embedding", "id": run})
    assert combined["totals"] == {"matched": 2, "measured_input": 19, "unmeasured": 1}
    assert inv._read({"read": "embedding", "embedding_id": uuid4().hex})["totals"] is None


def test_published_method_visibility_and_worker_recheck(user_factory):
    import pytest
    from fastapi import HTTPException

    from sherpa import chat_methods
    admin, _ = login(user_factory, "admin")
    member, uid = login(user_factory, "user")
    previous = store.get_system_settings().get("ai_registry")
    addr = "http://localhost:11439"
    profiles = [{"name": "sample", "chat": True, "label": "標準", "audience": "all"},
                {"name": "restricted", "chat": True, "label": "管理用", "audience": "admin"}]
    try:
        store.set_system_settings("admin", {"ai_registry": {addr: {"name": "検証用", "models": profiles}}})
        assert len(admin.get("/chat/methods").json()) == 2
        response = member.get("/chat/methods")
        assert response.status_code == 200 and "restricted" not in response.text and addr not in response.text
        option, = response.json()
        queued = {**store.get_settings(uid), "method_id": option["id"]}
        selected, current = chat_methods.for_worker(uid, queued, False)
        assert selected["ollama_url"] == addr
        assert current["model_catalog"]["ollama"]["codex"]["default"] == "sample"
        profiles[0]["audience"] = "admin"
        store.set_system_settings("admin", {"ai_registry": {addr: {"name": "検証用", "models": profiles}}})
        with pytest.raises(HTTPException) as exc:
            chat_methods.for_worker(uid, queued, False)
        assert exc.value.status_code in (403, 409)
        assert member.get("/chat/methods").json() == []
    finally:
        store.set_system_settings("admin", {"ai_registry": previous})


def test_chat_assignment_swap_is_atomic_and_scoped_to_interactive_chat(user_factory):
    from sherpa import ai_targets, chat_methods
    from sherpa.routers.extras import ai_registry, method_assignments

    admin, uid = login(user_factory, "admin")
    member, _ = login(user_factory, "user")
    original = store.get_system_settings()
    external = ai_targets.codex_target(store.get_system_run_settings(), original)
    saved = {key: original.get(key) for key in ("ai_registry", chat_methods.DEFAULT_KEY, "chat_method_templates")}
    a, b = "http://localhost:11437", "http://localhost:11438"
    try:
        store.set_system_settings(uid, {"chat_method_templates": None})
        state = admin.get("/admin/ai").json()
        connections = state["connections"]
        for addr, label in ((a, "標準"), (b, "任意の名前")):
            connections[addr] = {"name": label, "models": [
                {"name": "sample", "label": label, "description": label+"の説明", "chat": True, "audience": "all"}]}
        payload = {"connections": connections, "revision": state["revision"], "chat_default": [a, "sample"]}
        assert admin.put("/admin/ai", json=payload).status_code == 422
        payload["approved"] = True
        assert member.put("/admin/ai", json=payload).status_code == 403
        assert admin.put("/admin/ai", json=payload).status_code == 200
        assert admin.put("/admin/ai", json=payload).status_code == 409
        old = chat_methods.default_token(store.get_system_settings(), {})
        method_assignments.record(store.get_system_settings(), a, ai_registry.Model(name="sample", chat=True),
                                  ["codex.codex"], {"results": [{"id":"codex.codex","status":"ok"}], "run_id":"example"}, uid)
        state = admin.get("/admin/ai").json()
        assert state["chat_default"] == [a, "sample"] and state["checks"][a]["sample"] == "ok"
        payload.update(revision=state["revision"], chat_default=[b, "sample"])
        left, right = (connections[k]["models"][0] for k in (a, b))
        for key in ("label", "description"):
            left[key], right[key] = right[key], left[key]
        right["audience"] = "admin"
        assert admin.put("/admin/ai", json=payload).status_code == 409
        right["audience"] = "all"
        assert admin.put("/admin/ai", json=payload).status_code == 200
        system = store.get_system_settings()
        new = chat_methods.default_token(system, {})
        assert new and old and old != new
        assert chat_methods.resolve(system, {}, "user", new, False)[0]["ollama_url"] == b
        assert chat_methods.default_token(system, {"codex_model_provider": "openai"}) is None
        assert chat_methods.default_token(system, {"ollama_url": a}) is None
        assert ai_targets.codex_target(store.get_system_run_settings(), system) == external
        assert admin.get("/admin/ai").json()["embed"] == state["embed"]
        assert all(system.get(k) == original.get(k) for k in ("model_catalog", "ollama_url", "ollama_embed_url"))
        public = member.get("/chat/methods").json()
        assert [(m["label"], m["description"]) for m in public if m["default"]] == [("標準", "標準の説明")]
        assert old not in str(public)
    finally:
        store.set_system_settings(uid, saved)


def test_answer_route_is_numbered_and_paths_are_rechecked(user_factory, monkeypatch):
    from psycopg.types.json import Json

    from sherpa.routers import ops_trace
    from sherpa.store.db import _connect

    admin, uid = login(user_factory, "admin")
    selected = {"target": "e"*64, "host": "example.invalid", "kind": "ollama", "model": "demo"}
    monkeypatch.setattr(inv, "_config", lambda: ({}, selected))
    seen = []
    monkeypatch.setattr(ops_assistant, "ask", lambda s, t, p: seen.append(p) or {"answer": "D1を確認"})
    monkeypatch.setattr(ops_trace.doc_reach, "doc_reachable", lambda path, world: True)
    conv = store.create_conversation(user_id=uid, world="v1")
    cid = conv["id"]
    store.add_message(cid, "user", "質問")
    mid = store.add_message(cid, "assistant", "回答", lens="qa", answer={
        "referenced_docs": [{"path": "app/main.py", "ranges": [[2, 6]]}]})["id"]
    calls = {"missing": 0, "route": [{"tool": "es_search", "status": "ok", "query": "internal term",
                                      "docs": [{"doc": "app/main.py", "rank": 2},
                                               {"doc": "app/other.py", "rank": 1}]}]}
    with _connect() as c:
        c.execute("INSERT INTO investigation_records(message_id,conversation_id,complete,detail) VALUES (%s,%s,true,%s)",
                  (mid, cid, Json({"calls": calls})))
    base = "/admin/investigations"
    body = {"question": f"回答 A-{mid} を調べて", "target": selected["target"]}
    first = admin.post(base, json=body)
    assert first.status_code == 200, first.text
    path = base + "/" + str(first.json()["id"])
    assert seen[0]["answer_route"]["documents"][0]["opened"]
    assert seen[0]["answer_route"]["documents"][1]["ranks"] == [1]
    assert "app/" not in str(seen) and "internal term" not in str(seen)
    assert "app/" not in str(inv._get(first.json()["id"]))
    detail = f"/admin/answers?fmt=route&query=A-{mid}"
    assert "app/other.py" in admin.get(detail).text
    assert "internal term" not in admin.get(detail).text
    assert "app/other.py" in admin.get(path).text
    monkeypatch.setattr(ops_trace.doc_reach, "doc_reachable", lambda path, world: False)
    assert "app/" not in admin.get(path).text
    assert "app/" not in admin.get(detail).text
    bad = {**body, "question": "回答 A-999999991", "investigation": first.json()["id"], "revision": 1}
    assert admin.post(base, json=bad).status_code == 200
    assert "error" in seen[-1]["answer_route"]
    follow = {**bad, "question": "D2は？", "revision": 2}
    assert admin.post(base, json=follow).status_code == 200
    assert seen[-1]["answer_route"]["answer_id"] == mid
    assert "app/" not in str(seen) and "digest" not in str(seen)
    with _connect() as c:
        c.execute("UPDATE investigation_records SET truncated=true WHERE message_id=%s", (mid,))
    assert admin.post(base, json={**follow, "revision": 3}).status_code == 200
    assert "error" in seen[-1]["answer_route"]
    store.set_message_personal(mid)
    assert admin.post(base, json=body).status_code == 200
    assert "error" in seen[-1]["answer_route"]


def test_operations_model_save_and_reset(user_factory):
    admin, uid = login(user_factory, "admin")
    addr = "http://localhost:11439"
    before = store.get_system_settings()
    try:
        model = {"name": "audit-demo", "chat": True, "audience": "admin", "label": "診断用"}
        store.set_system_settings(uid, {"ai_registry": {addr: {"name": "ローカル", "models": [model]}}})
        data = admin.get("/admin/ai").json()
        choice = {"connection": addr, "model": model["name"], "purpose": "ops", "revision": data["revision"]}
        assert admin.post("/admin/ai/use", json=choice).status_code == 422
        result = admin.post("/admin/ai/use", json={**choice, "approved": True})
        assert result.status_code == 200, result.text
        saved = admin.get("/admin/ai").json()
        assert saved["ops_active"]["model"] == model["name"]
        assert saved["ops_model"] == [addr, model["name"]]
        assert admin.post("/admin/ai/use", json={**choice, "approved": True}).status_code == 409
        result = admin.post("/admin/ai/use", json={"connection": "", "model": "", "purpose": "ops_reset",
                                                  "revision": saved["revision"], "approved": True})
        assert result.status_code == 200 and "ops_model" not in store.get_system_settings()
    finally:
        store.set_system_settings(uid, {k: before.get(k) for k in ("ai_registry", "ops_model")})


def test_method_templates_are_private_until_assigned(user_factory):
    from sherpa.store.db import _METHOD_TEMPLATES

    admin, uid = login(user_factory, "admin")
    member, _ = login(user_factory, "user")
    original = store.get_system_settings()
    keys = ("chat_method_templates", "ai_registry", "chat_method_default")
    try:
        store.set_system_settings(uid, {k: None for k in keys})
        assert admin.get("/admin/ai").json()["templates"] == []
        store.set_system_settings(uid, {"chat_method_templates": _METHOD_TEMPLATES})
        state = admin.get("/admin/ai").json()
        assert len(state["templates"]) == 3 and not member.get("/chat/methods").json()
        pending = state["templates"] + [{"label": "レビュー", "description": "変更内容を点検"}]
        def save(rows):
            return admin.put("/admin/ai", json=dict(revision=state["revision"], connections=state["connections"],
                                                     templates=rows, approved=True))
        assert save(pending + [pending[0]]).status_code == 422
        assert save(pending).status_code == 200
        assert save([]).status_code == 409
        assert "ai_registry" not in store.get_system_settings()
        assert member.get("/chat/methods").json() == []
        state = admin.get("/admin/ai").json()
        addr = "http://localhost:11437"
        state["connections"][addr] = {"name": "試験用", "models": [
            dict(name="demo-3", chat=True, audience="admin", label="レビュー")]}
        conflict = admin.put("/admin/ai", json={"revision": state["revision"], "connections": state["connections"]})
        assert conflict.status_code == 409 and "未割り当て" in conflict.text
        assert admin.get("/admin/ai").json()["templates"] == pending
        state["connections"][addr]["models"] = [
            dict(name=f"demo-{i}", chat=True, audience="all", **row) for i, row in enumerate(pending)]
        assert save([]).status_code == 200
        public = member.get("/chat/methods").json()
        assert {item["label"] for item in public} == {row["label"] for row in pending}
        assert not admin.get("/admin/ai").json()["templates"]
        assert "chat_method_default" not in store.get_system_settings()

        state = admin.get("/admin/ai").json()
        model = state["connections"][addr]["models"][-1]
        revised = {"label": "確認用", "description": "変更後の説明"}
        model.update(**revised, audience="admin")
        assert save([]).status_code == 200
        assert revised["label"] not in {item["label"] for item in member.get("/chat/methods").json()}
        state = admin.get("/admin/ai").json()
        model = state["connections"][addr]["models"][-1]
        assert model["label"] == revised["label"] and model["description"] == revised["description"]
        model.update(label="", description="", audience="", external=False)
        assert save([revised]).status_code == 200
        state = admin.get("/admin/ai").json()
        assert state["templates"] == [revised] and state["connections"][addr]["models"][-1] == model
        assert save([]).status_code == 200
        assert admin.get("/admin/ai").json()["templates"] == []
    finally:
        store.set_system_settings(uid, {k: original.get(k) for k in keys})


def test_external_method_requires_explicit_admin_grant_on_public_chat(user_factory):
    from sherpa.routers.extras import ai_registry

    admin, uid = login(user_factory, "admin")
    member, _ = login(user_factory, "user")
    original = store.get_system_settings()
    saved = {k: original.get(k) for k in ("ai_registry", "chat_method_templates")}
    try:
        state = admin.get("/admin/ai").json()
        models = state["connections"]["cloud"]["models"]
        item = {"name": "sample-brief", "label": "要約用", "audience": "all", "chat": True}
        models.append(item)
        payload = {"connections": state["connections"], "revision": state["revision"]}
        assert admin.put("/admin/ai", json=payload).status_code == 200
        state = admin.get("/admin/ai").json()
        assert not state["connections"]["cloud"]["models"][-1]["external"]
        payload["revision"] = state["revision"]
        item["external"] = "true"
        assert admin.put("/admin/ai", json=payload).status_code == 422
        item.update(external=True, audience="admin")
        assert admin.put("/admin/ai", json=payload).status_code == 422
        item["audience"] = "all"
        assert member.put("/admin/ai", json=payload).status_code == 403
        assert admin.put("/admin/ai", json=payload).status_code == 200
        state = admin.get("/admin/ai").json()
        assert state["connections"]["cloud"]["models"][-1]["external"]
        assert "external_target" not in state["connections"]["cloud"]["models"][-1]
        changed = {**store.get_system_settings(), "openai_endpoint_kind": "azure",
                   "openai_base_url": "https://example.invalid/openai"}
        assert not ai_registry.registry(changed)["cloud"]["models"][-1]["external"]
        payload["revision"] = state["revision"]
        item["name"] = "another"
        assert admin.put("/admin/ai", json=payload).status_code == 409
    finally:
        store.set_system_settings(uid, saved)


def test_remove_connections_guard_usage_credentials_and_reregistration(user_factory):
    import secrets

    from sherpa import keys
    from sherpa.providers import _codex_openai_compat_block_reason

    admin, uid = login(user_factory, "admin")
    member, _ = login(user_factory, "user")
    local, embed = "http://localhost:11437", "http://localhost:11438"
    endpoint = "/admin/ai/connections/remove"
    before = store.get_system_settings()
    secret = secrets.token_hex(24)
    values = {"openai_endpoint_kind": "azure", "openai_base_url": "https://sample.example.com/openai/v1",
              "openai_auth_header": "api-key", "openai_api_key": secret,
              "ollama_url": local, "ollama_embed_url": embed, "embed_provider": "ollama",
              "vlm": {"provider": "ollama"}, "arms_enabled": ["vision"],
              "ai_registry": {addr: {"name": name, "models": [{"name": "test", "chat": True}]}
                              for addr, name in (("cloud", "クラウド"), (local, "社内"), (embed, "検索"))}}
    protected = frozenset({"openai_api_key", "ai_registry"})
    restore = {key: before.get(key) for key in (*values, "cloud_connection_removed", "openai_api_version")}
    try:
        store.set_system_settings(uid, values, secret_keys=protected)
        state = admin.get("/admin/ai").json()
        assert "視覚" in state["removals"][local]["reason"]
        assert "埋め込み" in state["removals"][embed]["reason"]
        payload = dict(connection="cloud", revision=state["removals"]["cloud"]["revision"], approved=True)
        assert member.post(endpoint, json=payload).status_code == 403
        assert admin.post(endpoint, json={**payload, "approved": False}).status_code == 422
        assert admin.post(endpoint, json={**payload, "connection": local}).status_code == 409
        replacement = secrets.token_hex(24)
        store.set_system_settings(uid, {"openai_api_key": replacement}, secret_keys=protected)
        assert admin.post(endpoint, json=payload).status_code == 409
        assert store.get_system_settings()["openai_api_key"] == replacement
        payload["revision"] = admin.get("/admin/ai").json()["removals"]["cloud"]["revision"]
        assert admin.post(endpoint, json=payload).status_code == 200
        current = store.get_system_settings()
        assert not any(current.get(k) for k in ("openai_base_url", "openai_api_key", keys.KEY_TARGET_FIELD))
        assert "削除" in _codex_openai_compat_block_reason({}, system_settings=current)
        assert "cloud" not in admin.get("/admin/ai").json()["connections"]
        assert admin.post(endpoint, json=payload).status_code != 200
        assert admin.put("/admin/settings", json={"openai_endpoint_kind": "openai"}).status_code == 200
        assert not store.get_system_settings().get("cloud_connection_removed")
        store.set_system_settings(uid, {"arms_enabled": ["ooxml"]})
        state = admin.get("/admin/ai").json()
        assert state["connections"]["cloud"]["models"] == []
        payload.update(connection=local, revision=state["removals"][local]["revision"])
        assert admin.post(endpoint, json=payload).status_code == 200
        saved = admin.get("/admin/ai").json()
        assert set(saved["connections"]) == {embed, "cloud"}
        assert store.get_system_settings()["ollama_embed_url"] == embed
        audit = str(store.list_audit(actor=uid))
        assert secret not in audit and replacement not in audit
    finally:
        store.set_system_settings(uid, restore, secret_keys=protected)


def test_method_order_preserves_visibility_default_tokens_and_rename(user_factory):
    from sherpa import chat_methods

    admin, uid = login(user_factory, "admin")
    member, _ = login(user_factory, "user")
    original = store.get_system_settings()
    a, b = "http://localhost:11437", "http://localhost:11438"
    rows = {addr: {"name": label, "models": [{"name": "sample", "chat": True, "audience": "all", "label": label}]}
            for addr, label in ((a, "標準"), (b, "詳細"))}
    rows[a]["models"].append({"name": "other", "chat": True, "audience": "admin", "label": "管理用"})
    values = {"ai_registry": rows, chat_methods.DEFAULT_KEY: chat_methods.binding(original, a, "sample"),
              "chat_method_templates": [{"label": "未使用", "description": ""}], chat_methods.ORDER_KEY: None}
    try:
        store.set_system_settings(uid, values)
        state = admin.get("/admin/ai").json()
        before = member.get("/chat/methods").json()
        order = ["管理用", "詳細", "未使用", "標準"]
        data = dict(method_order=order, connections={}, revision=state["revision"], approved=True)
        assert member.put("/admin/ai", json=data).status_code == 403
        assert admin.put("/admin/ai", json={**data, "method_order": order[:3] + ["詳細"]}).status_code == 422
        assert admin.put("/admin/ai", json=data).status_code == 200
        assert admin.put("/admin/ai", json=data).status_code == 409
        assert store.get_system_settings()["ai_registry"] == rows
        assert [m["label"] for m in admin.get("/chat/methods").json()] == ["管理用", "詳細", "標準"]
        after = member.get("/chat/methods").json()
        assert [m["label"] for m in after] == ["詳細", "標準"]
        assert {m["id"] for m in after} == {m["id"] for m in before}
        assert after[1]["default"] and not after[0]["default"]
        state = admin.get("/admin/ai").json()
        state["connections"][b]["models"][0]["label"] = "さらに詳しく"
        assert admin.put("/admin/ai", json={"connections": state["connections"], "revision": state["revision"]}).status_code == 200
        assert member.get("/chat/methods").json()[0]["label"] == "さらに詳しく"
    finally:
        store.set_system_settings(uid, {k: original.get(k) for k in values})


def test_remove_legacy_local_chat_only(user_factory):
    from sherpa import model_catalog

    admin, uid = login(user_factory, "admin")
    local, name = "http://localhost:11434", "cloud-demo"
    row = {"name": name, "chat": True}
    settings = {"ollama_url": local, "codex_default_model_provider": "ollama", "chat_method_default": None,
                "model_catalog": {"codex": {"codex": {"allowed": [name], "default": name}}},
                "ai_registry": {"cloud": {"name": "クラウド", "models": [row]},
                                local: {"name": "Ollama", "models": [row, {"name": "bge-m3", "embed": True}]}},
                model_catalog.OLLAMA_INHERITANCE_DISABLED: None}
    original = store.get_system_settings()
    try:
        store.set_system_settings(uid, settings)
        state = admin.get("/admin/ai").json()
        assert state["legacy_ollama"] == [local, name]
        assert not any(ref[:2] == [local, name] for ref in state["uses"])
        state["connections"][local]["models"].pop(0)
        payload = {"connections": state["connections"], "revision": state["revision"], "approved": True}
        assert admin.put("/admin/ai", json=payload).status_code == 200
        saved = admin.get("/admin/ai").json()
        assert saved["legacy_ollama"] is None and saved["chat_default"] is None
        assert [m["name"] for m in saved["connections"][local]["models"]] == ["bge-m3"]
        assert saved["connections"]["cloud"]["models"][0]["name"] == name
    finally:
        store.set_system_settings(uid, {k: original.get(k) for k in settings})


def test_tool_switch_admin_only_and_stale_check_skips(user_factory):
    from sherpa.providers.codex.tool_env import DISABLED_KEY

    admin, uid = login(user_factory, "admin")
    user, _ = login(user_factory, "user")
    before = store.get_system_settings().get(DISABLED_KEY)
    route = "/admin/ops/tools"
    change = {"name": "mmdc", "enabled": False}
    assert user.post(route, json=change).status_code == 403
    assert admin.post(route, json={**change, "name": "unknown"}).status_code == 422
    try:
        assert admin.post(route, json=change).json() == {"enabled": False}
        items = admin.get("/admin/ops/checks").json()["checks"]
        assert not next(i for i in items if i["id"] == "tools.mmdc")["enabled"]
        response = admin.post("/admin/ops/checks", json={"ids": ["tools.mmdc"]})
        assert response.json()["results"][0]["status"] == "skipped"
        assert admin.post(route, json={**change, "enabled": True}).json() == {"enabled": True}
        assert "mmdc" not in (store.get_system_settings().get(DISABLED_KEY) or [])
    finally:
        store.modify_system_setting(uid, DISABLED_KEY, lambda _: before)


def test_assistant_observes_server_and_skips_disabled_tool(user_factory, monkeypatch, tmp_path):
    from sherpa import log_setup
    from sherpa.providers.codex.tool_env import DISABLED_KEY

    admin, uid = login(user_factory, "admin")
    target = {"target": "d"*64, "host": "example.invalid", "kind": "ollama", "model": "demo"}
    monkeypatch.setattr(inv, "_config", lambda: ({}, target))
    monkeypatch.setattr(log_setup, "run_dir", lambda: tmp_path)
    (tmp_path / "errors.log").write_text("TimeoutError: private-example")
    seen = []

    def ask(settings, destination, payload):
        seen[:] = payload["observations"]
        if not seen:
            return {"reads": [{"read": k} for k in ("server", "errors", "database")]}
        if len(seen) == 3:
            return {"reads": [{"read": "tools"}, {"read": "tool_probe", "tool": "mmdc"}]}
        return {"answer": "確認しました"}

    monkeypatch.setattr(ops_assistant, "ask", ask)
    before = store.get_system_settings().get(DISABLED_KEY)
    try:
        store.modify_system_setting(uid, DISABLED_KEY, lambda _: ["mmdc"])
        response = admin.post("/admin/investigations", json={"question": "図を作れません", "target": target["target"]})
        assert response.status_code == 200
        assert "private-example" not in str(seen)
        assert "connections" in json.loads(seen[2]["data"])
        assert json.loads(seen[-1]["data"])["status"] == "skipped"
        record = admin.get("/admin/investigations/" + str(response.json()["id"])).json()
        refs = record["turns"][-1]["references"]
        assert refs[-1]["tool"] == "mmdc" and refs[-1]["status"] == "skipped"
    finally:
        store.modify_system_setting(uid, DISABLED_KEY, lambda _: before)
