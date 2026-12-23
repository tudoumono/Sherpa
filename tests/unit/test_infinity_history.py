"""Infinity の確認結果の引き当てと、一括確認の待機中に登録が変わったときの扱い。"""
import copy
import hashlib
import json
import urllib.error

import pytest

from sherpa import infinity
from sherpa.routers import ops_admin
from sherpa.routers.extras import ai_registry as ai
from sherpa.routers.extras import method_assignments
from test_infinity_checks import (  # noqa: F401  (fixture を再利用)
    A, B, MODEL, REQUEST, _bulk, _check, _last_run, _targets, _view, env, ops,
)


def _record_ok(settings, addr):
    run = {"run_id": "sample", "results": [{"id": "api.embed", "status": "ok"}]}
    method_assignments.record(settings, addr, ai.Model(name=MODEL, embed=True), ["api.embed"], run, "admin")


def test_ollama_success_is_not_shown_for_infinity_at_the_same_url(env):  # noqa: F811
    row = env.settings["ai_registry"][A]
    row["models"][0]["rerank"] = False
    del row["kind"]
    _record_ok(env.settings, A)
    assert _view()["checks"] == {A: {MODEL: "ok"}}
    row["kind"] = "infinity"
    assert _view()["checks"] == {}
    _check(A)
    assert _view()["checks"] == {A: {MODEL: "ok"}}


def test_existing_ollama_signature_is_unchanged():
    """更新前に残した確認結果を引き続き引ける。期待値は種別を加える前の計算の材料から求める。"""
    addr = "http://localhost:11434"
    model = {"name": "sample", "embed": True}
    target = {"connection": addr, "model": "sample", "destination": addr, "version": None}
    before = json.dumps([target, [False, False, True], None, None], sort_keys=True)
    for system in ({}, {"ai_registry": {addr: {"name": "Ollama", "models": [model]}}}):
        assert method_assignments._signature(system, addr, model) == hashlib.sha256(before.encode()).hexdigest()


@pytest.mark.parametrize("use, path, label", [("embed", "embeddings", "埋め込み"), ("rerank", "rerank", "再ランキング")])
def test_partial_failure_replaces_the_earlier_full_success(ops, use, path, label):  # noqa: F811
    _bulk(_targets(connection=B))
    assert _view()["checks"] == {B: {MODEL: "ok"}}

    ops.server.answers[path] = urllib.error.URLError(ConnectionRefusedError("private"))
    _bulk(_targets(connection=B, use=use))
    view = _view()
    assert view["checks"] == {B: {MODEL: "ng"}} and view["check_failures"] == {B: {MODEL: [label]}}

    ops.server.answers.clear()
    _bulk(_targets(connection=B, use=use))
    assert _view()["checks"] == {B: {MODEL: "incomplete"}}  # もう一方の用途は今回確認していない
    _bulk(_targets(connection=B))
    assert _view()["checks"] == {B: {MODEL: "ok"}}


def test_single_use_model_is_complete_with_its_only_use(ops):  # noqa: F811
    ops.settings["ai_registry"][B]["models"][0]["embed"] = False
    _bulk(_targets(connection=B))
    assert _view()["checks"] == {B: {MODEL: "ok"}}


@pytest.mark.parametrize("change, statuses, sent", [
    ("use", ["ok", "ok", "ok", "incomplete"], [A + "/embeddings", A + "/rerank", B + "/embeddings"]),
    ("model", ["ok", "ok", "incomplete", "incomplete"], [A + "/embeddings", A + "/rerank"]),
    ("connection", ["ok", "ok", "incomplete", "incomplete"], [A + "/embeddings", A + "/rerank"]),
])
def test_unregistered_while_waiting_is_not_sent_and_left_unconfirmed(ops, change, statuses, sent):  # noqa: F811
    original = copy.deepcopy(ops.settings)

    def unregister(body):
        rows = ops.settings["ai_registry"]
        if change == "connection":
            rows.pop(B, None)
        elif change == "model":
            rows[B]["models"] = []
        else:
            rows[B]["models"][0]["rerank"] = False
        return ops.server.embeddings(body)

    ops.server.answers["embeddings"] = unregister
    _bulk(_targets())
    rows = _last_run(ops)["results"]
    assert [row["status"] for row in rows] == statuses and ops.server.paths() == sent
    assert "登録が解除された" in rows[-1]["reason"]
    assert _view()["checks"] == {A: {MODEL: "ok"}}

    ops.server.answers.clear()
    ops.settings.update(original)
    assert _view()["checks"][B] == {MODEL: "incomplete"}
    _bulk(_targets())
    assert _view()["checks"] == {A: {MODEL: "ok"}, B: {MODEL: "ok"}}


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("change", ["use", "model"])
def test_unregistered_during_an_individual_check_is_not_sent(env, change, background):  # noqa: F811
    original = copy.deepcopy(env.settings)

    def unregister(body):
        row = env.settings["ai_registry"][B]
        if change == "model":
            row["models"] = []
        else:
            row["models"][0]["rerank"] = False
        return env.server.embeddings(body)

    env.server.answers["embeddings"] = unregister
    _check(background=background)
    rows = _last_run(env)["results"]
    assert [row["status"] for row in rows] == ["ok", "incomplete"] and "登録が解除された" in rows[1]["reason"]
    assert env.server.paths() == [B + "/embeddings"]

    env.settings.update(copy.deepcopy(original))
    assert _view()["checks"] == {B: {MODEL: "incomplete"}}
    # 下書きの確認は登録を条件にしないので、同じ変更があっても続ける
    run = _check(draft=ai.Model(name=MODEL, embed=True, rerank=True))
    assert [row["status"] for row in run["results"]] == ["ok", "ok"]

    env.server.answers.clear()
    env.settings.update(original)
    assert {row["status"] for row in _check()["results"]} == {"ok"}


def _latest_rows():
    run = ops_admin.checks(REQUEST)["history"][0]
    return run["conditions"]["source"], [(row["id"], row["status"], row.get("target")) for row in run["results"]]


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("fault, status", [("down", "ng"), ("unexpected", "incomplete")])
def test_individual_result_keeps_its_target_in_the_history(ops, monkeypatch, fault, status, background):  # noqa: F811
    def unexpected(*args, **kw):
        raise RuntimeError("private")

    def target(addr):
        return {"connection": addr, "model": MODEL}

    _bulk(_targets(use="embed"))
    assert _latest_rows() == ("system", [("infinity.embed", "ok", target(A)), ("infinity.embed", "ok", target(B))])

    for row in ops.settings["ai_registry"].values():
        for model in row["models"]:
            model["rerank"] = False
    with monkeypatch.context() as patch:
        if fault == "down":
            ops.server.answers["embeddings"] = urllib.error.URLError(ConnectionRefusedError("private"))
        else:
            patch.setattr(infinity, "embed", unexpected)
        _check(B, background=background)
        assert _latest_rows() == ("model", [("infinity.embed", status, target(B))])

    ops.server.answers.clear()
    _check(B, background=background)
    assert _latest_rows() == ("model", [("infinity.embed", "ok", target(B))])
    _check(B, background=background, draft=ai.Model(name=MODEL, embed=True))
    assert _latest_rows() == ("model", [("infinity.embed", "ok", None)])


def test_unregistered_draft_can_still_be_checked_individually(env):  # noqa: F811
    name = "demo/draft"
    run = _check(A, model=name, draft=ai.Model(name=name, embed=True, rerank=True))
    assert {row["status"] for row in run["results"]} == {"ok"}
    assert env.server.paths() == [A + "/embeddings", A + "/rerank"]
