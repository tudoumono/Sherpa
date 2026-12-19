"""公開した調べ方だけを、選んだ割り当てで実行する。"""
from __future__ import annotations

import pytest
import test_ext_codex_jobs as base
from test_ext_codex_jobs import _db, fake_codex

from sherpa import keys, store
from sherpa.store import codex_jobs as jobs


def _publish(name="fake-method", external=True):
    def row(model, label, audience, enabled):
        return {"name": model, "chat": True, "label": label, "description": "資料を調査",
                "audience": audience, "external": enabled, "external_target": keys.openai_key_target(
                    store._read_system_settings_fresh())}
    rows = [row(name, "標準", "all", external), row("other", "非公開", "all", False),
            row("internal", "内部", "admin", True)]
    store.set_system_settings("admin", {"ai_registry": {"cloud": {"name": "クラウド", "models": rows}}})


@pytest.fixture
def published(fake_codex):
    previous = store._read_system_settings_fresh().get("ai_registry")
    issued = base._new_keys("method")[0]
    try:
        _publish()
        yield issued
    finally:
        store.set_system_settings("admin", {"ai_registry": previous})


def _options(issued):
    r = base.client.get("/ext/v1/methods", headers={"X-API-Key": issued["key"]})
    assert r.status_code == 200
    return r.json()["methods"]


def _selection(issued):
    item, = _options(issued)
    assert set(item) == {"label", "method_id", "description", "default", "revision"}
    assert item["label"] == "標準"
    return {k: item[k] for k in ("method_id", "revision")}


def test_method_roundtrip_and_depth(published):
    key = published["key"]
    choice = _selection(published)
    job_id = base._submit_job(key, "対象の資料は？", depth="deep", **choice)
    assert jobs.get_job(job_id)["depth"] == "deep"
    assert base._dispatch_and_wait(job_id)["status"] == "completed"
    result = base._result(job_id, key).json()
    assert {k: result[k] for k in choice} == choice


@pytest.mark.parametrize("change", ["reassign", "disable", "key"])
def test_selected_job_rechecks_before_execution(published, change):
    key = published["key"]
    choice = _selection(published)
    job_id = base._submit_job(key, "確認", **choice)
    if change == "reassign":
        _publish("replacement")
        current = _selection(published)
        assert current["method_id"] == choice["method_id"] and current["revision"] != choice["revision"]
    elif change == "disable":
        _publish(external=False)
        assert _options(published) == []
    else:
        with store._connect() as c:
            c.execute("UPDATE api_keys SET permissions=ARRAY['doc'] WHERE id=%s", (published["id"],))
    job = base._dispatch_and_wait(job_id)
    assert job["status"] == "failed" and not job.get("answer")
    if change != "key":
        assert job["error_code"] == "method_unavailable"
        response = base._submit({"world": "v1", "query": "確認", "scope_all": True, **choice}, key)
        assert response.status_code == 409


def test_method_requires_a_pair(published):
    choice = _selection(published)
    for name, value in choice.items():
        response = base._submit({"world": "v1", "query": "確認", "scope_all": True, name: value}, published["key"])
        assert response.status_code == 422
