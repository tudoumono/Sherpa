"""管理者用経路の境界と埋め込み中断時の計測。"""
import pytest
from fastapi import HTTPException

from sherpa import embeddings, metering, ops_assistant
from sherpa.ingest import background
from sherpa.routers import ops_investigations as inv


def test_failed_ingest_retains_measured_usage(monkeypatch):
    saved=[]
    def batch(texts,config):
        metering.acc_add({"input_tokens":7})
    monkeypatch.setattr(embeddings,"_embed_batch",batch)
    monkeypatch.setattr(metering,"record",lambda *a,**kw:saved.append((a,kw)))
    background.bind_run(17)
    try:
        assert embeddings.embed(["test"],{"provider":"openai","model":"sample","dim":1}) is None
    finally:
        background.unbind_run()
    [(args,kw)] = saved
    assert args[3]["input_tokens"] == 7
    assert kw["meta"]["ingest_run_id"]==17
    assert kw["meta"]["completed"] is False
    assert kw["meta"]["embedding_id"]
    assert kw["meta"]["attempts"]==1


def test_forbidden_request_never_reaches_reader(monkeypatch):
    monkeypatch.setattr(ops_assistant,"ask",lambda *_:{"read":"change_settings"})
    with pytest.raises(HTTPException):
        ops_assistant.investigate({},"x","q",[],[],lambda _:pytest.fail("実行禁止"))
    with pytest.raises(HTTPException):
        inv._read({"read":"shell"})


def test_assistant_cannot_run_checks(monkeypatch):
    replies=iter([{"read":"resources"},{"answer":"回答","checks":["safe","write","arbitrary"]}])
    monkeypatch.setattr(ops_assistant,"ask",lambda *_:next(replies))
    options=[{"id":key,"label":key,"temporary_write":key=="write"} for key in ("safe","write")]
    calls=[]
    answer,checks=ops_assistant.investigate({},"x","q",[],options,lambda r:calls.append(r["read"]))
    assert answer=="回答" and checks==["safe"] and calls==["resources"]


def test_external_confirmation_pending():
    settings={"codex_default_model_provider":"openai","external_send_review":"broken"}
    with pytest.raises(HTTPException):
        ops_assistant.destination(settings)


def test_answer_diagnostics_expose_only_recorded_signals():
    from sherpa.routers import admin_answers

    row = {"notice_kinds": ["resume_restarted", "listing_failed", "hidden"],
           "agents": [{"compactions": [2, "hidden", True], "arguments": "hidden"}],
           "tools": [{"tool": "view_image", "calls": 1}, {"tool": "personal_search"}]}
    item = admin_answers._detail(row)
    assert item["compaction_rounds"] == [[2]]
    assert item["signals"] == ["resume_restarted", "listing_failed"]
    assert "hidden" not in str(item) and "personal_search" not in str(item)
