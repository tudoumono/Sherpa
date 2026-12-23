"""新規の資料フォルダの初回登録を、割り当て済みの Infinity だけに送る試験。
登録行と公開状態の作成・取り込みの記録は実 DB、許可の確認と次元の測定・取り込みの仕上げは本物を流す。偽物は設定・フォルダの台帳の読み取り・HTTP を開く所・仕上げより前の取り込みの中身。
"""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from sherpa import (
    corpus_docs,
    disk_estimate,
    embed_config,
    embed_request,
    embeddings,
    llm,
    metering,
    store,
    webhooks,
    world_admin_service,
    worlds,
)
from sherpa.es import missing_vectors
from sherpa.ingest import jobs, ocr_text_sync, resource_meter, substage
from sherpa.ingest.runs import full_run, run_state, stage_progress
from sherpa.publication import binding, manifest, state, updates
from sherpa.routers.ingest_messages import last_failure_message
from sherpa.routers.world_admin import base, dispatch, models, registry

URL, MODEL = "https://gpu.internal:7997", "demo/new"


def _finish(world, run_id):
    """本物の仕上げを流し、回の成功・フォルダの署名・公開記録を実 DB に確定する。"""
    mark = stage_progress._stage_writer_mark()
    rs = run_state._RunState(world, None, True, run_id, "sync", True)
    rs.sig, rs.manifest = "sig", {}
    try:
        return full_run._stage_finalize(rs)
    finally:
        substage.unbind()
        resource_meter.end()
        stage_progress._close_stage_writers(mark)


def _last_sig(world):
    with store._connect() as c:
        return c.execute("SELECT last_sig FROM worlds WHERE world_id=%s", (world,)).fetchone()["last_sig"]


@pytest.fixture
def env(monkeypatch):
    store.init_schema()
    world = "sample_" + uuid4().hex
    system = {"ollama_url": "http://localhost:11434", "embed_provider": "ollama",
              "ollama_allowlist": ["gpu.internal:7997"],
              "ai_registry": {URL: {"name": "検索用", "kind": "infinity",
                                    "models": [{"name": MODEL, "embed": True, "rerank": False}]}},
              "infinity_keys": {URL: {"key": "example-key", "mark": "a"}},
              "ai_assignments": {"embed": {"connection": URL, "model": MODEL}}}
    r = SimpleNamespace(world=world, system=system, rows={}, sent=[], down=False, seen=[], notified=[],
                        result=None, error=None, keep_row=True, before_row=lambda: None)

    def send(request, timeout=None):
        body = json.loads(request.data)
        r.sent.append(request.full_url)
        if r.down:
            raise urllib.error.HTTPError(request.full_url, 503, "", {}, io.BytesIO(b""))
        rows = [{"index": i, "embedding": [0.5] * 4} for i in range(len(body["input"]))]
        return io.BytesIO(json.dumps({"model": body["model"], "data": rows}).encode())

    def ingest(world_id, root, **kw):
        r.seen.append((binding.current(world_id), embed_config.cfg(probe=False)))
        r.before_row()
        store.upsert_world(world_id, f"/sample/{world_id}")
        if r.keep_row:
            r.rows[world_id] = {"world_id": world_id, "root_path": root, "last_sig": "sig"}
        else:
            store.delete_world_row(world_id)
        if r.error:
            raise r.error
        return r.result or _finish(world_id, kw["run_id"])

    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    for name in ("get_system_settings", "_read_system_settings_fresh"):
        monkeypatch.setattr(store, name, lambda **kw: dict(system))
    monkeypatch.setattr(store, "list_worlds_db", lambda **kw: list(r.rows.values()))
    monkeypatch.setattr(store, "get_world", lambda w: r.rows.get(w))
    monkeypatch.setattr(store, "world_by_root",
                        lambda root: next((x for x in r.rows.values() if x["root_path"] == root), None))
    monkeypatch.setattr(worlds, "register", ingest)
    monkeypatch.setattr(manifest, "scan", lambda *a, **k: ("sig", {}, "access"))
    monkeypatch.setattr(missing_vectors, "count_missing_vectors", lambda w: 0)
    monkeypatch.setattr(corpus_docs, "scan_report", lambda w, expected_rels=None: {"document_count": 0})
    monkeypatch.setattr(ocr_text_sync, "drop_after_publish", lambda *a: None)
    monkeypatch.setattr(llm, "urlopen_no_redirect", send)
    monkeypatch.setattr(embed_request, "_sleep", lambda s: None)
    monkeypatch.setattr(metering, "record", lambda *a, **k: None)
    monkeypatch.setattr(webhooks, "notify_run_terminal", lambda *a, **k: r.notified.append(a))
    try:
        yield r
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM public.search_publications WHERE world=%s", (world,))
            c.execute("DELETE FROM ingest_runs WHERE version=%s", (world,))
        store.delete_world_row(world)


def _register(env, embedding="normal"):
    """取り込みワーカーと同じ入口から新規登録を流し、回の記録を返す。"""
    run_id = store.start_ingest_run(env.world)["id"]
    jobs.run_job("register", env.world, {"path": "/sample", "root": "/sample", "embedding": embedding}, run_id)
    return next(x for x in store.list_ingest_runs(env.world) if x["id"] == run_id)


def _only_infinity(env):
    return all(url.startswith(URL + "/") for url in env.sent)


def test_first_registration_ingests_and_searches_with_the_assigned_infinity(env):
    run = _register(env)

    assert run["status"].startswith("auto_published") and _last_sig(env.world) == "sig" and len(env.notified) == 1
    assert state.read(env.world)["revision"] == 1      # 公開記録の保存は成功の確定と一緒の 1 回だけ
    record, config = env.seen[0]
    assert record["slot"] == "A" and (config["provider"], config["url"], config["model"], config["dim"]) == (
        "infinity", URL, MODEL, 4)
    live = state.read(env.world)["live"]
    assert (live["status"], live["sig"], live["access"]) == ("ready", "sig", "access") and live["published_at"]
    assert "example-key" not in json.dumps(live)

    env.system["ai_assignments"] = {}      # 後で割り当てを外しても、公開後の質問は作成時のモデルで処理する
    with binding.select(env.world, live):
        assert embed_config.cfg(probe=False)["provider"] == "infinity"
    assert env.sent and _only_infinity(env)


def _not_allowed(env):
    env.system["ollama_allowlist"] = []


def _not_registered(env):
    env.system["ai_registry"][URL]["models"] = []


def _down(env):
    env.down = True


@pytest.mark.parametrize(("arrange", "embedding", "sends"), [
    (_not_allowed, "normal", False), (_not_registered, "normal", False), (_down, "normal", True),
    (lambda env: None, "defer", False)])
def test_unusable_infinity_stops_registration_without_another_destination(env, arrange, embedding, sends):
    arrange(env)
    run = _register(env, embedding)

    assert env.seen == [] and env.rows == {} and state.read(env.world) is None
    assert bool(env.sent) is sends and _only_infinity(env)
    assert run["status"] == "failed" and env.notified == [(env.world, run["id"], "register", "failed")]
    flags = run["extraction_snapshot"]["flags"]
    assert [f["reason"] for f in flags] == ["infinity_unavailable"]
    assert "Infinity" in last_failure_message("failed", [f["reason"] for f in flags], flags)


def test_registration_recovers_after_infinity_comes_back(env):
    env.down = True
    assert _register(env)["status"] == "failed"
    env.down = False
    _register(env)
    assert env.seen[0][1]["provider"] == "infinity" and state.read(env.world)["live"]["sig"] == "sig"


@pytest.mark.parametrize("disabled", [False, True])
def test_registration_without_a_usable_assignment_keeps_the_existing_path(env, monkeypatch, disabled):
    if disabled:
        monkeypatch.setenv("SHERPA_DISABLE_EMBED", "1")
    else:
        env.system["ai_assignments"] = {}
    _register(env)
    record, config = env.seen[0]
    assert record is None and (config is None if disabled else config["provider"] == "ollama")
    assert env.sent == [] and state.read(env.world) is None


def test_existing_registration_never_switches_to_the_assignment(env):
    """公開状態も前回の署名も無い登録済みのフォルダを、割り当てだけを理由に切り替えない。"""
    env.rows["other"] = {"world_id": "other", "root_path": "/other", "last_sig": None}
    seen = []
    updates.register(env.world, lambda: seen.append(binding.current()))
    updates.run("other", "refresh", lambda: seen.append(binding.current()))
    assert seen == [None, None] and env.sent == []
    assert state.read(env.world) is None and state.read("other") is None


@pytest.mark.parametrize("keep_row", [False, True])
def test_failed_registration_keeps_the_destination_only_while_the_folder_remains(env, keep_row):
    env.error, env.keep_row = RuntimeError("register 失敗"), keep_row
    with pytest.raises(world_admin_service.WorldAdminUnavailableError, match="register 失敗"):
        _register(env)
    data = state.read(env.world)
    assert (data["live"]["settings"]["provider"] == "infinity" and not data["busy"]) if keep_row else data is None


def _leave_state(world):
    slot = dict(state.new_slot("A", {"provider": "ollama"}), status="ready")
    with store._connect() as c:
        state.begin(c, world, slot)
    return state.read(world)


def test_nothing_is_saved_until_the_folder_row_is_created(env):
    """行を作る前に落ちても、公開状態だけが残って次の登録を妨げることがない。"""
    before = []
    env.before_row = lambda: before.append((store.get_world_root(env.world), state.read(env.world)))
    _register(env)
    assert before == [(None, None)]
    assert store.get_world_root(env.world) and state.read(env.world)["live"]["settings"]["provider"] == "infinity"


def test_folder_row_is_rolled_back_when_the_publication_cannot_be_created(env):
    left = []
    env.before_row = lambda: left.append(_leave_state(env.world))
    with pytest.raises(world_admin_service.WorldAdminUnavailableError):
        _register(env)
    assert left and store.get_world_root(env.world) is None


def test_state_left_without_a_folder_is_not_inherited(env):
    left = _leave_state(env.world)
    _register(env)
    live = state.read(env.world)["live"]
    assert live["settings"]["provider"] == "infinity" and live["id"] != left["live"]["id"]


@pytest.mark.parametrize("published", [False, True])
def test_updating_a_registered_folder_does_not_touch_its_publication(env, published):
    root = f"/sample/{env.world}"
    store.upsert_world(env.world, root)
    before = _leave_state(env.world) if published else None
    with binding.select(env.world, dict(state.new_slot("A", {"provider": "infinity"}), status="ready")):
        row = store.upsert_world(env.world, root, label="変更後")
    assert row["label"] == "変更後" and "inserted" not in row and state.read(env.world) == before


def test_folder_registered_after_the_check_keeps_its_publication(env):
    """登録が無いと確かめた直後に別の処理が登録を終えても、その公開状態を消さない。"""
    store.upsert_world(env.world, f"/sample/{env.world}")
    before = _leave_state(env.world)
    with pytest.raises(HTTPException) as refused:
        updates.register(env.world, lambda: pytest.fail("登録済みのフォルダを取り込んだ"))
    assert refused.value.status_code == 409 and state.read(env.world) == before


def test_interrupted_registration_resumes_with_the_same_infinity(env):
    env.result = {"status": "failed", "interrupted": True}
    run_id = _register(env)["id"]
    assert state.read(env.world)["live"]["sig"] is None

    env.system["ai_assignments"] = {}
    seen = []

    def resume():
        seen.append(embed_config.cfg(probe=False)["provider"])
        return _finish(env.world, run_id)

    updates.run(env.world, "refresh", resume)
    data = state.read(env.world)
    assert seen == ["infinity"] and _only_infinity(env)
    assert (data["live"]["sig"], data["revision"], _last_sig(env.world)) == ("sig", 1, "sig")


def test_registration_does_not_succeed_when_the_publication_cannot_be_saved(env, monkeypatch):
    """公開記録を保存できなければ、回の成功もフォルダの署名も残さず、成功も知らせない。直れば続きから確定できる。"""
    save = state.save_update

    def broken(c, data, items):
        save(c, data, items)
        raise RuntimeError("保存失敗")

    with monkeypatch.context() as m:
        m.setattr(state, "save_update", broken)
        with pytest.raises(world_admin_service.WorldAdminUnavailableError, match="保存失敗"):
            _register(env)
    run = store.list_ingest_runs(env.world)[0]
    data = state.read(env.world)
    assert run["status"] == "extracting" and _last_sig(env.world) is None and env.notified == []
    assert data["live"]["sig"] is None and data["revision"] == 0 and state.files(env.world, data["live"]) is None

    updates.run(env.world, "refresh", lambda: _finish(env.world, run["id"]))
    assert state.read(env.world)["live"]["sig"] == _last_sig(env.world) == "sig" and len(env.notified) == 1


def test_source_changed_before_the_confirmation_does_not_succeed(env, monkeypatch):
    monkeypatch.setattr(manifest, "scan", lambda *a, **k: ("changed", {}, "access"))
    with pytest.raises(world_admin_service.WorldAdminUnavailableError):
        _register(env)
    assert _last_sig(env.world) is None and state.read(env.world)["live"]["sig"] is None and env.notified == []


@pytest.mark.parametrize("record", [None, {"status": "building", "sig": None}, {"status": "ready", "sig": "old"}])
def test_only_the_first_ingest_confirms_the_publication_with_the_run(env, record):
    with binding.select(env.world, record):
        assert state.first_update(env.world, "sig") is None


def test_deferred_first_registration_is_refused_before_it_is_queued(env, monkeypatch):
    queued = []
    monkeypatch.setattr(base, "_current_user", lambda request: {"uid": "admin1"})
    monkeypatch.setattr(base, "_require_admin", lambda user: None)
    monkeypatch.setattr(world_admin_service, "resolve_root", lambda path: path)
    monkeypatch.setattr(dispatch, "_dispatch", lambda *a, **k: queued.append(a) or (1, True))
    request = models.WorldReq(path="/sample", label="sample", world_id=env.world)

    with pytest.raises(HTTPException, match="次元が未確認") as refused:
        registry.world_create(request, None, defer_embedding=True)
    assert refused.value.status_code == 409 and queued == [] and env.sent == []

    registry.world_create(request, None)
    env.system["ai_assignments"] = {}
    registry.world_create(request, None, defer_embedding=True)
    assert len(queued) == 2


def test_estimate_before_registration_does_not_probe_the_previous_provider(env, monkeypatch):
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: {"provider": "ollama", "model": "m", "dim": None})
    env.system["ai_assignments"], assigned = {}, env.system["ai_assignments"]
    assert disk_estimate._embed_dim(None) == (4096, False)
    env.system["ai_assignments"] = assigned
    monkeypatch.setattr(embeddings, "cfg", lambda *a, **k: pytest.fail("登録前に従来の接続先へ次元を確認した"))
    assert disk_estimate._embed_dim(None) == (4096, False)
