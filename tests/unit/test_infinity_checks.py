"""登録済みの Infinity のモデル一覧の取得と動作確認。HTTP の送信・設定の保存先・監査の保存先だけを差し替える。"""
import copy
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from sherpa import llm, ops_background, ops_checks, store
from sherpa.routers import ops_admin
from sherpa.routers.extras import ai_registry as ai

LOCAL = "http://localhost:11434"
A, B = "http://gpu.internal:7997", "http://gpu.internal:7998"
MODEL = "demo/shared"
REQUEST = SimpleNamespace(headers={})


class Server:
    """送信を記録し、パスごとの応答を返す。`answers` に置いた応答・例外・関数を優先する。"""

    def __init__(self):
        self.sent = []
        self.answers = {}

    def open(self, request, timeout=None):
        body = json.loads(request.data) if request.data else None
        self.sent.append((request.full_url, body))
        assert request.full_url.startswith((A + "/", B + "/")), "登録した Infinity 以外へ送った"
        assert not {"authorization", "api-key"} & {name.lower() for name, _ in request.header_items()}
        path = request.full_url.rsplit("/", 1)[1]
        answer = self.answers.get(path, getattr(self, path))
        answer = answer(body) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    def models(self, body):
        return {"data": [{"id": MODEL}, {"id": "demo/other"}]}

    def embeddings(self, body):
        rows = [{"index": i, "embedding": [0.1, 0.2, 0.3]} for i in range(len(body["input"]))]
        return {"model": body["model"], "data": rows[::-1]}

    def rerank(self, body):
        return {"model": body["model"], "results": [{"index": i, "relevance_score": 0.5 - i}
                                                    for i in range(len(body["documents"]))]}

    def paths(self):
        return [url for url, _ in self.sent]


@pytest.fixture
def env(monkeypatch):
    both = {"name": MODEL, "embed": True, "rerank": True}
    models = [ai.Model(**both).model_dump()]
    settings = {"ollama_url": LOCAL, "embed_provider": "ollama", "openai_api_key": "sample-central-key",
                "ollama_allowlist": ["gpu.internal:7997", "gpu.internal:7998"],
                "ai_registry": {"cloud": {"name": "クラウド", "models": []}, LOCAL: {"name": "Ollama", "models": []},
                                A: {"name": "検索用A", "kind": "infinity", "models": copy.deepcopy(models)},
                                B: {"name": "検索用B", "kind": "infinity", "models": models}}}
    audits = []
    server = Server()

    def audit(uid, action, kind, resource, detail=None, **kw):
        audits.append({"action": action, "resource_id": resource, "detail": copy.deepcopy(detail)})

    def list_audit(action=None, limit=100, **kw):
        return [row for row in reversed(audits) if row["action"] == action][:limit]

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    monkeypatch.setattr(ai.base, "_current_user", lambda request: {"uid": "admin", "role": "admin"})
    monkeypatch.setattr(ai, "_indices", lambda s: [])
    for name in ("get_system_settings", "_read_system_settings_fresh"):
        monkeypatch.setattr(store, name, lambda **kw: copy.deepcopy(settings))
    monkeypatch.setattr(store, "set_system_settings", lambda *a, **kw: pytest.fail("確認で設定を保存した"))
    monkeypatch.setattr(store, "list_worlds_db", lambda: [])
    monkeypatch.setattr(store, "audit", audit)
    monkeypatch.setattr(store, "list_audit", list_audit)
    monkeypatch.setattr(ai.probes, "admin_ollama_test", lambda *a, **kw: pytest.fail("Ollama の経路に送った"))
    monkeypatch.setattr(llm, "urlopen_no_redirect", server.open)
    monkeypatch.setattr(ops_background, "_latest", {})
    monkeypatch.setattr(ops_background.ops_stop, "start", lambda name, task, *args: task(*args))
    return SimpleNamespace(settings=settings, audits=audits, server=server)


def _view():
    return ai.get_ai(REQUEST)


def _discover(connection=A, approved=True, revision=None):
    body = {"revision": revision or _view()["revision"], "connection": connection, "approved": approved}
    return ai.discover(ai.Discovery(**body), REQUEST)


def _check(connection=B, *, background=False, revision=None, **kw):
    body = {"revision": revision or _view()["revision"], "approved": True, "model": MODEL, **kw}
    return ai.use_model(ai.Choice(purpose="check", connection=connection, **body), REQUEST, background=background)


def _by_id(run):
    return {row["id"]: row for row in run["results"]}


def _refused(status, call, *args, **kw):
    with pytest.raises(HTTPException) as exc:
        call(*args, **kw)
    assert exc.value.status_code == status


def test_model_list_is_read_from_the_registered_connection(env):
    before = copy.deepcopy(env.settings)
    result = _discover()
    assert result["ok"] and result["models"] == ["demo/other", MODEL]
    assert env.server.sent == [(A + "/models", None)]
    assert [a["detail"] for a in env.audits if a["action"] == "infinity_endpoint.models"] == [{"host": "gpu.internal:7997"}]
    assert env.settings == before


@pytest.mark.parametrize("answer, stage", [
    (urllib.error.HTTPError(A, 503, "private", {}, None), "一覧の要求"),
    (urllib.error.HTTPError(A, 302, "private", {}, None), "一覧の要求"),
    (urllib.error.URLError(TimeoutError()), "接続と応答"),
    (urllib.error.URLError(ConnectionRefusedError("private")), "接続と応答"),
    ({"data": [{"id": ""}]}, "一覧の検証"),
])
def test_model_list_failure_names_the_stage_and_recovers(env, answer, stage):
    env.server.answers["models"] = answer
    response = _discover()
    assert isinstance(response, JSONResponse) and response.status_code == 422
    body = json.loads(response.body)
    assert next(s["label"] for s in body["stages"] if s["status"] == "ng") == stage
    assert "private" not in str(body)
    env.server.answers.clear()
    assert _discover()["ok"]


@pytest.mark.parametrize("call", [_discover, _check])
def test_unapproved_unregistered_stale_or_disallowed_requests_are_not_sent(env, monkeypatch, call):
    _refused(422, call, A, approved=False)
    _refused(422, call, "http://other.internal:7997")
    _refused(409, call, A, revision="old")
    env.settings["ollama_allowlist"] = ["gpu.internal:7998"]
    _refused(422, call, A)
    env.settings["ollama_allowlist"].append("gpu.internal:7997")
    revision = _view()["revision"]
    with monkeypatch.context() as patch:
        patch.setattr(ai.base, "_current_user", lambda request: {"uid": "reader", "role": "user"})
        _refused(403, call, A, revision=revision)
    assert env.server.sent == [] and env.audits == []
    call(A)
    assert env.server.sent


def test_failed_audit_stops_before_sending(env, monkeypatch):
    def broken(*args, **kw):
        raise OSError("audit")

    monkeypatch.setattr(store, "audit", broken)
    for call in (_discover, _check):
        with pytest.raises(OSError):
            call()
    assert env.server.sent == [] and not ops_checks.running.locked()


@pytest.mark.parametrize("background", [False, True])
def test_check_infers_with_every_registered_use_and_records_the_result(env, background):
    before = copy.deepcopy(env.settings)
    _check(background=background)
    assert env.server.paths() == [B + "/embeddings", B + "/rerank"]
    assert all(body["model"] == MODEL for _, body in env.server.sent)
    run, = [a["detail"] for a in env.audits if a["action"] == "admin.ops.result"]
    rows = _by_id(run)
    assert {cid: row["status"] for cid, row in rows.items()} == {"infinity.embed": "ok", "infinity.rerank": "ok"}
    assert "3次元" in rows["infinity.embed"]["note"] and rows["infinity.rerank"]["host"] == "gpu.internal:7998"
    texts = [*env.server.sent[0][1]["input"], env.server.sent[1][1]["query"]]
    assert not any(text in json.dumps(env.audits, ensure_ascii=False) for text in [*texts, "sample-central-key"])
    assert _view()["checks"] == {B: {MODEL: "ok"}}  # 同名でも別ポートの A は未確認のまま
    assert env.settings == before


@pytest.mark.parametrize("use, path", [("embed", "/embeddings"), ("rerank", "/rerank")])
def test_only_the_selected_use_is_checked(env, use, path):
    run = _check(draft=ai.Model(name=MODEL, **{use: True}))
    assert env.server.paths() == [B + path] and list(_by_id(run)) == ["infinity." + use]


def test_draft_cannot_ask_infinity_for_chat(env):
    _refused(422, _check, draft=ai.Model(name=MODEL, embed=True, chat=True))
    _refused(422, _check, draft=ai.Model(name=MODEL))
    assert env.server.sent == []


@pytest.mark.parametrize("path, use, answer, failed_stage, cause", [
    ("embeddings", "embed", {"model": "demo/other", "data": []}, "応答の検証", "応答したモデルを確認できない"),
    ("embeddings", "embed", {"model": MODEL, "data": []}, "応答の検証", "埋め込みの応答形式"),
    ("embeddings", "embed", urllib.error.HTTPError(B, 503, "private", {}, None), "推論の要求", "サーバー側のエラー（5xx）"),
    ("embeddings", "embed", urllib.error.URLError(TimeoutError()), "推論の要求", "時間切れ"),
    ("rerank", "rerank", {"model": "demo/other", "results": []}, "応答の検証", "応答したモデルを確認できない"),
    ("rerank", "rerank", {"model": MODEL, "results": [{"index": 0, "relevance_score": 1.0}] * 2}, "応答の検証",
     "再ランキングの応答形式"),
    ("rerank", "rerank", urllib.error.URLError(ConnectionRefusedError("private")), "推論の要求", "通信が中断"),
])
def test_failure_stays_in_its_use_and_recovers(env, path, use, answer, failed_stage, cause):
    label, other = {"embed": ("埋め込み", "rerank"), "rerank": ("再ランキング", "embed")}[use]
    env.server.answers[path] = answer
    rows = _by_id(_check())
    row = rows["infinity." + use]
    assert (row["status"], row["failed_stage"], row["reason"]) == ("ng", failed_stage, cause)
    assert rows["infinity." + other]["status"] == "ok"
    view = _view()
    assert view["checks"][B][MODEL] == "ng" and view["check_failures"][B][MODEL] == [label]
    assert view["check_diagnostics"][B][MODEL][0]["title"] == cause
    assert "private" not in str(env.audits)

    env.server.answers.clear()
    assert _by_id(_check())["infinity." + use]["status"] == "ok"
    assert _view()["checks"][B][MODEL] == "ok" and not _view()["check_failures"]


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("change, status", [("allowlist", "ng"), ("removed", "incomplete")])
def test_permission_is_read_again_before_each_send(env, change, status, background):
    original = copy.deepcopy(env.settings)

    def revoke(body):
        if change == "allowlist":
            env.settings["ollama_allowlist"] = []
        else:
            del env.settings["ai_registry"][B]
        return env.server.embeddings(body)

    env.server.answers["embeddings"] = revoke
    _check(background=background)
    run = [a["detail"] for a in env.audits if a["action"] == "admin.ops.result"][-1]
    row = _by_id(run)["infinity.rerank"]
    assert (row["status"], row["failed_stage"]) == (status, "接続先の確認")
    assert env.server.paths() == [B + "/embeddings"]

    env.server.answers.clear()
    env.settings.update(original)
    assert {row["status"] for row in _check()["results"]} == {"ok"}


def test_unreadable_settings_or_disabled_embedding_is_not_reported_as_success(env, monkeypatch):
    def unreadable(**kw):
        raise ConnectionError("private")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_read_system_settings_fresh", unreadable)
        assert {row["status"] for row in _check()["results"]} == {"incomplete"}
        assert env.server.sent == [] and "private" not in str(env.audits)
    with monkeypatch.context() as patch:
        patch.setenv("SHERPA_DISABLE_EMBED", "1")
        rows = _by_id(_check())
        assert (rows["infinity.embed"]["status"], rows["infinity.rerank"]["status"]) == ("skipped", "ok")
        assert env.server.paths() == [B + "/rerank"]
    assert {row["status"] for row in _check()["results"]} == {"ok"}


@pytest.fixture
def ops(env, monkeypatch):
    monkeypatch.setattr(ops_admin, "_current_user", lambda request: {"uid": "admin", "role": "admin"})
    return env


def _targets(**want):
    return [t for t in ops_admin.checks(REQUEST)["models"]["targets"] if all(t[k] == v for k, v in want.items())]


def _bulk(targets, *, background=True, **kw):
    models = [{k: t[k] for k in ("connection", "model", "use")} for t in targets]
    body = {"models": models, "revision": _view()["revision"], "approved": True, **kw}
    return ops_admin.execute(ops_admin.Checks(**body), REQUEST, background=background)


def _last_run(env):
    return [a["detail"] for a in env.audits if a["action"] == "admin.ops.result"][-1]


def test_operations_list_names_registered_targets_and_marks_assigned_ones(ops, monkeypatch):
    ops.settings["ai_assignments"] = {"embed": {"connection": B, "model": MODEL}}
    assert [(t["connection"], t["use"]) for t in _targets()] == [(A, "embed"), (A, "rerank"), (B, "embed"), (B, "rerank")]
    assert [(t["connection"], t["use"], t["label"]) for t in _targets(assigned=True)] == [
        (B, "embed", f"検索用B / {MODEL} / 埋め込み")]
    assert _targets(in_use=True) == []  # 指定しただけでは使用中にしない
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    assert {t["use"] for t in _targets(enabled=True)} == {"rerank"}
    assert ops.server.sent == []


def test_models_used_by_search_data_are_listed_and_checked_apart_from_assigned_ones(ops, monkeypatch):
    ops.settings["ai_assignments"] = {"embed": {"connection": A, "model": MODEL}}
    published = [(B, MODEL, "embed", "公開中の検索データB")]
    monkeypatch.setattr(ai.references, "published_uses", lambda: published)

    def listed(**want):
        return [(t["connection"], t["use"]) for t in _targets(**want)]

    assert listed(in_use=True) == [(B, "embed")] and listed(assigned=True) == [(A, "embed")]
    _bulk(_targets(in_use=True))
    assert ops.server.paths() == [B + "/embeddings"]

    with monkeypatch.context() as patch:
        patch.setattr(ai, "_indices", lambda s: [{"world": "demo", "status": "確認できません", "unavailable": True}])
        assert listed(in_use=True) == [(B, "embed")] and listed(in_use=None) == [(A, "embed")]

    def broken():
        raise OSError("private")

    with monkeypatch.context() as patch:
        patch.setattr(ai.references, "published_uses", broken)
        assert listed(in_use=None) == [(A, "embed"), (B, "embed")] and ops_admin.checks(REQUEST)["checks"]
    assert listed(in_use=None) == [] and listed(in_use=True) == [(B, "embed")]


def test_bulk_check_sends_only_to_the_selected_targets(ops):
    ops.settings["ai_assignments"] = {"rerank": {"connection": B, "model": MODEL}}
    before = copy.deepcopy(ops.settings)
    assert _bulk(_targets(assigned=True)).status_code == 202
    assert ops.server.paths() == [B + "/rerank"]
    assert _view()["checks"] == {B: {MODEL: "incomplete"}}  # 一部の用途だけではモデル全体を確認済みにしない

    ops.server.sent.clear()
    _bulk([*_targets(), *_targets()])
    assert ops.server.paths() == [A + "/embeddings", A + "/rerank", B + "/embeddings", B + "/rerank"]
    run = _last_run(ops)
    assert [(r["target"]["connection"], r["id"], r["status"]) for r in run["results"]] == [
        (addr, cid, "ok") for addr in (A, B) for cid in ("infinity.embed", "infinity.rerank")]
    started = [a["detail"] for a in ops.audits if a["action"] == "admin.ops.start"][-1]
    assert [t["connection"] for t in started["targets"]] == [A, A, B, B]
    assert _view()["checks"] == {A: {MODEL: "ok"}, B: {MODEL: "ok"}}
    assert ops_admin.checks(REQUEST)["history"][0]["settings_changed"] is False
    assert ops.settings == before


@pytest.mark.parametrize("fault", ["down", "disallowed"])
def test_one_failed_target_does_not_stop_the_others_and_recovers(ops, fault):
    if fault == "down":
        failure = [urllib.error.URLError(ConnectionRefusedError("private"))]
        ops.server.answers["embeddings"] = lambda body: failure.pop() if failure else ops.server.embeddings(body)
        expected = ["ng", "ok", "ok", "ok"]
    else:
        ops.settings["ollama_allowlist"] = ["gpu.internal:7998"]
        expected = ["ng", "ng", "ok", "ok"]
    _bulk(_targets())
    assert [r["status"] for r in _last_run(ops)["results"]] == expected
    assert _view()["checks"] == {A: {MODEL: "ng"}, B: {MODEL: "ok"}}
    assert "private" not in str(ops.audits)
    if fault == "disallowed":
        assert ops.server.paths() == [B + "/embeddings", B + "/rerank"]

    ops.server.answers.clear()
    ops.settings["ollama_allowlist"] = ["gpu.internal:7997", "gpu.internal:7998"]
    _bulk(_targets())
    assert {r["status"] for r in _last_run(ops)["results"]} == {"ok"}


def test_disabled_embedding_is_skipped_in_bulk(ops, monkeypatch):
    monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    _bulk(_targets(connection=A))
    assert [r["status"] for r in _last_run(ops)["results"]] == ["skipped", "ok"]
    assert ops.server.paths() == [A + "/rerank"]


def test_bulk_check_refuses_invalid_requests_before_sending(ops, monkeypatch):
    targets = _targets()
    _refused(422, _bulk, targets, approved=False)
    _refused(409, _bulk, targets, revision="old")
    _refused(422, _bulk, targets, background=False)
    _refused(422, _bulk, targets, ids=["api.postgres"])
    _refused(422, _bulk, [*targets, {"connection": "http://other.internal:7997", "model": MODEL, "use": "embed"}])
    _refused(422, _bulk, [{"connection": LOCAL, "model": MODEL, "use": "embed"}])
    ops.settings["ai_registry"][A]["models"][0]["rerank"] = False
    _refused(422, _bulk, targets)
    _refused(422, ops_admin.execute, ops_admin.Checks(), REQUEST)
    with ops_checks.running:
        _refused(409, _bulk, _targets())
    revision = _view()["revision"]
    with monkeypatch.context() as patch:
        patch.setattr(ops_admin, "_current_user", lambda request: {"uid": "reader", "role": "user"})
        _refused(403, _bulk, targets, revision=revision)
    assert ops.server.sent == [] and ops.audits == [] and not ops_checks.running.locked()


def test_model_checks_are_not_offered_as_system_checks(env):
    assert not any(item["path"] == "infinity" for item in ops_checks.catalog())
    with pytest.raises(ValueError):
        ops_checks.run_checks(["infinity.embed"], False, "admin")
    with pytest.raises(ValueError):
        ops_background.start_checks(["infinity.embed"], False, "admin")
    assert env.server.sent == [] and not ops_checks.running.locked()
