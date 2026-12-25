"""初回の取り込みで、MD 化の終わった文書の断片を先に Infinity へ送る（`embed_early`）試験。
偽物は `test_infinity_ahead` と同じ（設定の保存先・HTTP を開く所・ES だけ）に、文書の一覧を足したもの。
"""
from __future__ import annotations

import io
import json
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_embed_keep import _sent, _vec
from test_infinity_ahead import HEAD, _cached, _expected, many  # noqa: F401
from test_infinity_embedding import W, _build, env  # noqa: F401

from sherpa import corpus_docs, embedding_choice, embeddings, es_publish, llm, metering, worlds
from sherpa.es import checkpoints, embed_early, embed_keep, indices, partial
from sherpa.ingest import background
from sherpa.ingest.derived import publish
from sherpa.ingest.runs import full_run
from sherpa.publication import binding
from tests._replace_row import offline_row


@pytest.fixture
def early(many, monkeypatch):  # noqa: F811
    monkeypatch.setattr(corpus_docs, "_iter_world_documents", lambda w, *, files, **kw: iter(
        [{"name": rel, "rel": rel, "ext": ".md", "branch": "office"} for _rp, rel in files]))
    monkeypatch.setattr(checkpoints, "_cache_free_bytes", lambda world: None)   # 実機のディスクの空きに左右されない
    with binding.select(W, many.slot):
        many.early = embed_early.EarlyEmbed(W)
        yield many
        many.early.close()
    assert many.active == 0


def _add_all(r) -> None:
    for rel in sorted(r.texts):
        r.early.add(Path(rel), rel)


def _assert_published(r) -> None:
    bodies = r.env.es["B"].published_bodies()
    assert sorted(b["text"] for b in bodies) == sorted(r.texts.values())
    for body in bodies:
        assert body["embedding"] == embeddings.vector_to_es_bytes(_vec(body["text"], 4, 1))


def test_conversion_does_not_wait_and_every_text_is_sent_once(early):
    added, waited = threading.Event(), []
    early.on_head = lambda: waited.append(added.wait(3))
    _add_all(early)      # 先頭の応答が返らなくても、全部の文書を受け取り終える
    added.set()
    held = {t for t in early.bodies if t.startswith("本文")}
    assert held and len(held) < len(early.texts)   # 送るのは並列の上限から決まる数まで
    early.early.finish()
    assert waited == [True] and early.peak <= 2 and set(_cached(early)) >= {HEAD, "本文01"}
    assert early.env.es["B"].created == []
    assert _build(early.slot).get("error") is None
    assert sorted(_sent(early.env)) == sorted(early.texts.values())
    _assert_published(early)


@pytest.mark.parametrize("case", ["published", "serial", "deferred", "unregistered", "low_space"])
def test_nothing_is_sent_early_when_not_allowed(early, monkeypatch, case):
    if case == "published":
        assert _build(early.slot).get("error") is None
        early.texts = {name: f"次の{text}" for name, text in early.texts.items()}
    elif case == "serial":
        early.env.system["embed_parallel"] = 1
    elif case == "unregistered":
        early.env.system["ai_registry"] = {}
    elif case == "low_space":
        monkeypatch.setattr(indices, "_es_free_bytes", lambda: es_publish.MIN_FREE_BYTES - 1)
    early.bodies.clear()
    with embedding_choice.selected("defer" if case == "deferred" else "normal"):
        _add_all(early)
        early.early.finish()
    assert early.bodies == []


@pytest.fixture
def stage(early, monkeypatch):
    monkeypatch.setattr(full_run.replace_guard, "indexed_es", lambda row: None)
    monkeypatch.setattr(partial, "_decide", lambda *a: partial._Decision(mode="full"))
    return early


def _es_stage(r):
    """先に送った分を持つ回として、取り込みの索引の段を流す。"""
    rs = SimpleNamespace(world=W, replace_row=offline_row(W), sig="sig", early_embed=r.early, esr=None, es_held=None,
                         progress=lambda *a, **k: None, es_progress=None)
    assert full_run._stage_es_build(rs) is None
    return rs


def test_destination_failure_stops_publication_without_resending(stage):
    stage.fail = HEAD
    _add_all(stage)
    stage.early._ahead.drain()
    stage.fail = None
    sent = list(stage.bodies)
    rs = _es_stage(stage)
    assert rs.es_held is None and stage.env.es["B"].created == []
    assert rs.esr["error"] == "embedding_incomplete" and rs.esr["embed_failed"] >= 1
    assert stage.bodies == sent                         # 索引の段では、直った後でも送り直さない
    saved = _cached(stage)
    assert HEAD not in saved and saved == _expected(saved)
    assert rs.esr["embed_metrics"]["new"] == len(saved)
    assert _build(stage.slot).get("error") is None      # 次の回は、取れた分を送り直さずに公開できる
    assert sorted(_sent(stage.env)) == sorted(stage.texts.values())
    _assert_published(stage)


def test_unexpected_exception_is_reported_and_stops_publication(stage, monkeypatch):
    def broken(self, rp, rel):
        raise ValueError("架空の不具合")

    monkeypatch.setattr(embed_early.EarlyEmbed, "_texts", broken)
    _add_all(stage)      # MD 化は続ける
    rs = _es_stage(stage)
    assert rs.es_held is None and rs.esr["error"].startswith("ValueError@")
    assert stage.bodies == [] and stage.env.es["B"].created == []


def test_refused_text_is_not_resent_and_the_rest_is_published(stage, monkeypatch):
    send, refused = llm.urlopen_no_redirect, []

    def refuse(request, timeout=None):
        if "本文02" in json.loads(request.data)["input"]:
            refused.append(request)
            raise urllib.error.HTTPError(request.full_url, 400, "", {}, io.BytesIO())
        return send(request, timeout)

    monkeypatch.setattr(llm, "urlopen_no_redirect", refuse)
    _add_all(stage)
    stage.early._ahead.drain()
    count, missing = len(refused), len(stage.early.run.refused)
    assert count and missing
    result = _es_stage(stage).es_held.finish()
    assert result.get("error") is None and len(refused) == count
    assert result["vectors_missing"] == missing
    assert result["embed_metrics"]["bundle_count"] == result["embed_metrics"]["distinct_inputs"] == len(stage.texts)


def test_early_sending_is_added_to_the_result_once(stage, monkeypatch):
    requests, count = [], metering.acc_add
    stage.on_request = lambda texts: set(texts) - set(embed_keep.REF_TEXTS) and requests.append(texts)   # 宛先の確かめだけの要求は結果に数えない
    # Infinity は使用量を返さないので、返す接続先になったときの合算を、計量の入口で 1 要求 10 トークンとして確かめる
    monkeypatch.setattr(metering, "acc_add", lambda _usage: count(
        {"input_tokens": 10, "cached_input_tokens": None, "output_tokens": 0, "reasoning_output_tokens": None}))
    stage.texts.update({"d07.md": "重複する文", "d20.md": "重複する文"})
    for rel in sorted(stage.texts)[:10]:   # 残りは索引の段が送る
        stage.early.add(Path(rel), rel)
    rs = _es_stage(stage)
    early = stage.early.run
    assert 0 < early.embedded_total <= 10
    result = rs.es_held.finish()
    metrics = result["embed_metrics"]
    assert (result["embedded"], result["reused"], metrics["new"], metrics["reused"]["total"]) == (23, 1, 23, 1)
    assert (metrics["bundle_count"], metrics["distinct_inputs"]) == (24, 23)
    assert metrics["api_calls"] == len(requests) > early.measure["api_calls"] > 0
    assert metrics["new_input_tokens"] == 10 * len(requests)
    assert sorted(_sent(stage.env)) == sorted(set(stage.texts.values()))


def test_only_an_infinity_destination_is_probed_for_its_dimension(early, monkeypatch):
    probes = []
    monkeypatch.setattr(embeddings, "cfg", lambda *a, probe=True, **kw: probes.append(probe) or {
        "provider": "ollama", "url": "http://localhost:11434", "model": "demo", "dim": None, "parallel": 4})
    _add_all(early)
    assert early.early.finish() is None
    assert probes == [False] and early.bodies == []


def test_waiting_paths_are_bounded_and_the_index_step_sends_the_rest(early, monkeypatch):
    monkeypatch.setattr(embed_early, "_MAX_DOCS", 3)
    go, held = threading.Event(), []
    early.on_request = lambda texts: any(t.startswith("本文") for t in texts) and go.wait(3)
    for rel in sorted(early.texts):
        early.early.add(Path(rel), rel)
        held.append(len(early.early._docs))
    go.set()
    assert max(held) == 3
    assert early.early.finish() is None
    assert _build(early.slot).get("error") is None
    assert sorted(_sent(early.env)) == sorted(early.texts.values())
    _assert_published(early)


def test_replaced_model_between_early_sending_and_the_index_is_not_mixed(early):
    _add_all(early)
    early.early.finish()
    assert _cached(early)
    early.env.flavor["demo/new"] = 0
    assert _build(early.slot)["error"] == "embed_model_mismatch" and early.env.es["B"].created == []


def test_stop_request_cancels_queued_texts_and_can_be_resumed(early, monkeypatch):
    monkeypatch.setattr(background, "_stop_event", threading.Event())
    monkeypatch.setattr(checkpoints, "_space_point", lambda world: None)
    early.on_request = lambda texts: any(t.startswith("本文") for t in texts) and background._stop_event.wait(3)
    background.bind_run(1)
    try:
        names = sorted(early.texts)
        for rel in names[:-1]:
            early.early.add(Path(rel), rel)
        background.request_stop()
        with pytest.raises(background.StopRequested):
            early.early.add(Path(names[-1]), names[-1])
        early.early.close()
        assert early.active == 0 and len([t for t in early.bodies if t.startswith("本文")]) <= 4   # 送信中の 2 本だけ
        background._stop_event.clear()
        early.on_request = lambda texts: None
        assert _build(early.slot).get("error") is None
        _assert_published(early)
    finally:
        background.unbind_run()


def test_only_documents_the_index_would_embed_are_sent(many, monkeypatch, tmp_path):  # noqa: F811
    """本物の派生の作成と文書の選別を通す: 秘匿名・ソース・テキスト資料は送らず、残りは索引の段と同じ断片を送る。"""
    root = tmp_path / "src"
    root.mkdir()
    many.texts = {"a.md": "架空の設計", "b.txt": "架空のメモ", ".env": "TOKEN=x", "c.py": "print(1)", "d.csv": "列1,列2\n1,2"}
    for name, text in many.texts.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(worlds, "world_dir", lambda w, *a, **k: str(root))
    monkeypatch.setattr(checkpoints, "_cache_free_bytes", lambda world: None)
    with binding.select(W, many.slot):
        early = embed_early.EarlyEmbed(W)
        publish.build_staged(root, worlds.derived_md_dir(W), world=W, on_file=early.add)
        early.finish()
    assert sorted(_sent(many.env)) == ["架空のメモ", "架空の設計"]


def test_pending_duplicate_does_not_retry_a_failed_request(stage, monkeypatch):
    send, attempts = llm.urlopen_no_redirect, []
    release = threading.Event()

    def refuse(request, timeout=None):
        texts = json.loads(request.data)["input"]
        if HEAD in texts:
            attempts.append(texts)
            release.wait(2)
            raise urllib.error.HTTPError(request.full_url, 422, "", {}, io.BytesIO())
        return send(request, timeout)

    monkeypatch.setattr(llm, "urlopen_no_redirect", refuse)
    stage.texts["d02.md"] = HEAD
    for rel in sorted(stage.texts)[:4]:
        stage.early.add(Path(rel), rel)
    release.set()
    stage.early._ahead.drain()
    for rel in ("d00.md", "d04.md"):
        stage.early.add(Path(rel), rel)
    stage.early.finish()
    assert len(attempts) == 1


def test_three_refused_groups_prevent_new_sends_in_index_step(stage, monkeypatch):
    send, attempts = llm.urlopen_no_redirect, []

    def refuse(request, timeout=None):
        texts = json.loads(request.data)["input"]
        if any(t.startswith("本文") for t in texts):
            attempts.append(texts)
            raise urllib.error.HTTPError(request.full_url, 422, "", {}, io.BytesIO())
        return send(request, timeout)

    monkeypatch.setattr(llm, "urlopen_no_redirect", refuse)
    for rel in sorted(stage.texts)[:6]:
        stage.early.add(Path(rel), rel)
    rs = _es_stage(stage)
    assert len(attempts) == 3 and rs.es_held is None


def _resume(r, names) -> None:
    """`names` の分だけ保存して止まった後の、次の回を始める。"""
    for rel in names:
        r.early.add(Path(rel), rel)
    r.early.finish()
    r.early = embed_early.EarlyEmbed(W)
    r.bodies.clear()


def test_resumed_run_sends_only_the_uncached_texts_early(stage):
    names = sorted(stage.texts)
    _resume(stage, names[:4])
    for rel in names[:4]:
        stage.early.add(Path(rel), rel)
    assert stage.bodies == []                    # 全部保存済みなら、照合の送信もしない
    for rel in ("d00.md", names[4]):             # 保存済みの文が混じるまとまり
        stage.early.add(Path(rel), rel)
    stage.early._ahead.drain()
    assert [t for t in stage.bodies if t.startswith("本文")] == ["本文04"]
    result = _es_stage(stage).es_held.finish()
    assert result.get("error") is None and "vectors_missing" not in result
    assert (result["embedded"], result["reused"]) == (len(names) - 4, 4)
    assert sorted(_sent(stage.env)) == sorted(stage.texts.values())
    _assert_published(stage)


def test_partially_cached_group_without_a_stored_mark_is_left_for_index_step(stage, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(embed_keep, "write_target", lambda *a: None)
        _resume(stage, ("d00.md", "d01.md"))
    for rel in ("d00.md", "d02.md", "d03.md", "d04.md"):
        stage.early.add(Path(rel), rel)
    assert stage.bodies == []
    assert _es_stage(stage).es_held.finish().get("error") is None
    _assert_published(stage)


@pytest.mark.parametrize("lose_mark", [False, True])
def test_resumed_run_does_not_mix_a_replaced_model(stage, monkeypatch, lose_mark):
    _resume(stage, ("d00.md", "d01.md"))
    saved = _cached(stage)
    if lose_mark:
        read = embed_keep._read_target
        def once(*args):
            monkeypatch.setattr(embed_keep, "_read_target", lambda *a: None)
            return read(*args)
        monkeypatch.setattr(embed_keep, "_read_target", once)
    stage.env.flavor["demo/new"] = 0
    for rel in ("d00.md", "d02.md"):
        stage.early.add(Path(rel), rel)
    rs = _es_stage(stage)
    assert rs.es_held is None and rs.esr["error"] == "embed_model_mismatch"
    assert not [t for t in stage.bodies if t.startswith("本文")]
    assert _cached(stage) == saved and stage.env.es["B"].created == []
