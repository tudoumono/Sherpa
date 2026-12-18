"""grep 用の OCR の平文: 公開で書く・DB だけから作り直す・公開済みでも無ければ作り直す・原本の変更と秘匿名・診断と修復。"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from sherpa import store, worlds
from sherpa.ingest import ai_observation, evidence_ir as IR, ocr_publish, ocr_router, ocr_text, ocr_text_check, ocr_text_sync
from sherpa.store import ocr_documents, ocr_jobs
from tests._replace_row import offline_row


_PROFILE = "sha256:" + "e" * 64
_ASSET = "sha256:" + "22" * 32
_CONTENT = "sha256:" + "a1" * 32


@pytest.fixture
def world():
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    name = "test-ocr-text-" + uuid.uuid4().hex
    yield name
    ocr_jobs.purge_world(name, row=offline_row(name, kind="delete"))


def _ir(content_hash: str = _CONTENT) -> IR.EvidenceIR:
    locator = IR.Locator(part="xl/drawings/drawing1.xml", sheet="手順", cell_range="C12:E20")
    coverage_id = IR.make_coverage_id("element", "picture", locator)
    return IR.EvidenceIR(
        schema_version=IR.EVIDENCE_IR_SCHEMA_VERSION, parser_profile=IR.EVIDENCE_PARSER_PROFILE,
        source=IR.EvidenceSource(file_type="xlsx", content_hash=content_hash),
        elements=[IR.EvidenceElement(
            element_id="pic1", type="picture", parent_id=None, order=1, value=None,
            locator=locator, coverage_id=coverage_id, extension={"asset_sha256": _ASSET})],
        coverage=[IR.CoverageItem(
            coverage_id=coverage_id, scope="element", detected_kind="picture", locator=locator,
            status="metadata_only", content_basis="pixel_only", reason_code="image_content_uninterpreted",
            parser_id="test", detail={})],
    )


def _manifest(rel: str, content_hash: str = _CONTENT, routes=(("r1", {"sheet": "手順", "cell_range": "C12:E20"}),)):
    decisions = [ocr_router.OCRRouteDecision(
        route_input_id=route_id, target_evidence_id="pic1", input_kind="asset", status="selected",
        reason_code="evidence_raster_asset", priority=100, asset_sha256=_ASSET, asset_rel_path="a.png",
        media_type="image/png", location=location) for route_id, location in routes]
    return ocr_router.OCRRouteManifest(
        schema_version=ocr_router.OCR_ROUTE_SCHEMA_VERSION, router_profile=ocr_router.OCR_ROUTER_PROFILE,
        source_rel_path=rel, source_content_hash=content_hash, decisions=decisions,
        route_manifest_hash="sha256:" + "c" * 64,
    )


def _read_all(world: str, ir: IR.EvidenceIR, text: str = "顧客情報変更\n保存") -> None:
    while (leased := ocr_jobs.lease_next("worker", lease_seconds=60, world=world, engine_profile_hash=_PROFILE)):
        route_id = leased["route_input_id"]
        observation_set = ai_observation.build(
            ir=ir, provider="paddleocr", model="m", execution_mode="local", prompt_schema_version="v1",
            preprocessing_profile="p", raw_response=route_id,
            inputs=[{"input_id": route_id, "target_evidence_id": "pic1", "asset_sha256": _ASSET,
                     "media_type": "image/png", "input_kind": "asset"}],
            observations=[{"input_id": route_id, "kind": "ocr_text", "text": line, "confidence": 0.5,
                           "searchable": True} for line in text.splitlines()],
        )
        assert ocr_jobs.complete_job(
            leased["id"], leased["lease_token"], observation_set_hash=observation_set.observation_set_hash,
            result_payload=json.loads(ai_observation.to_json_str(observation_set)),
            cache_input_fingerprint=_ASSET) is not None


def _publish(world: str, rel: str, root, ir: IR.EvidenceIR) -> str:
    return ocr_publish.publish_document(
        {"world": world, "source_rel_path": rel, "engine_profile_hash": _PROFILE},
        observation_root=root, load_ir=lambda _document: ir)


def _text_path(root, rel: str):
    return ocr_text.document_path(ocr_text.tree_dir(root), rel)


@pytest.fixture
def derived(tmp_path, monkeypatch):
    """公開中の派生の置き場を一時ディレクトリにする（Evidence は `_evidence` で置く）。"""
    root = tmp_path / "derived"
    monkeypatch.setattr(worlds, "derived_dir", lambda _world: root)
    return root


def _evidence(derived_root, rel: str, ir: IR.EvidenceIR | None) -> None:
    """公開中の派生の Evidence を置く（None なら消す＝原本が登録の外へ動いた）。"""
    path = derived_root / "ir" / (rel + ".evidence.json")
    if ir is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(IR.to_json_str(ir), encoding="utf-8")


def test_publication_writes_text_that_can_be_rebuilt_from_the_database_alone(world, tmp_path, derived):
    """同じ画像が 2 か所に貼られていても本文は 1 回。取り置きと古い行を掃除した後も、DB だけから同じ平文を作り直せる。"""
    rel = "手順書/操作.xlsx"
    _evidence(derived, rel, _ir())
    routes = (("r1", {"sheet": "手順", "cell_range": "C12:E20"}), ("r2", {"sheet": "一覧", "cell_range": "H3"}))
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel, routes=routes), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    path = _text_path(tmp_path, rel)
    written = path.read_text(encoding="utf-8")
    state = ocr_documents.publication_state(world, rel)
    assert ocr_text.is_current(path, source_rel_path=rel, source_content_hash=_CONTENT,
                               published_hash=state["published_hash"])
    assert written.splitlines()[0] == ocr_text.NOTICE
    assert written.count("顧客情報変更") == 1
    assert f"## 画像 a.png（画像 {_ASSET}） 場所: シート「一覧」 H3 ／ シート「手順」 C12:E20" in written

    ocr_jobs.prune_result_cache(world, used_before=datetime.now(timezone.utc) + timedelta(days=1))
    ocr_jobs.delete_outdated_terminal_jobs(world, rel, _CONTENT)
    path.unlink()
    assert ocr_text.rebuild(world, rel, observation_root=tmp_path) == "written"
    assert path.read_text(encoding="utf-8") == written


def test_already_published_document_rewrites_a_missing_or_mismatched_text(world, tmp_path):
    rel = "a.xlsx"
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    path = _text_path(tmp_path, rel)
    written = path.read_text(encoding="utf-8")

    path.unlink()
    assert _publish(world, rel, tmp_path, _ir()) == "current"
    assert path.read_text(encoding="utf-8") == written

    path.write_text(written.replace("# 公開: sha256:", "# 公開: sha256:0"), encoding="utf-8")
    assert _publish(world, rel, tmp_path, _ir()) == "current"
    assert path.read_text(encoding="utf-8") == written


def test_changed_source_drops_the_old_text_until_the_new_content_is_published(world, tmp_path):
    rel = "a.xlsx"
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    assert ocr_publish.drop_stale_text(world, rel, _CONTENT, observation_root=tmp_path) is False

    changed = "sha256:" + "b2" * 32
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel, changed), engine_profile_hash=_PROFILE)
    assert ocr_publish.drop_stale_text(world, rel, changed, observation_root=tmp_path) is True
    assert not _text_path(tmp_path, rel).exists()
    _read_all(world, _ir(changed), text="新しい画面")
    assert _publish(world, rel, tmp_path, _ir(changed)) == "published"
    assert "新しい画面" in _text_path(tmp_path, rel).read_text(encoding="utf-8")


def test_sensitive_document_never_gets_a_text(world, tmp_path):
    rel = "docs/credentials.xlsx"
    path = _text_path(tmp_path, rel)
    path.parent.mkdir(parents=True)
    path.write_text("古い平文\n", encoding="utf-8")
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    assert not path.exists()
    assert ocr_text.rebuild(world, rel, observation_root=tmp_path) == "unpublished"
    assert not path.exists()


def test_check_counts_missing_broken_and_orphan_texts_and_repair_fixes_them(world, tmp_path, monkeypatch, derived):
    source_root = tmp_path / "source"
    (source_root / "kept").mkdir(parents=True)
    (source_root / "kept" / "still.xlsx").write_bytes(b"x")
    monkeypatch.setattr(worlds, "world_dir", lambda _world: source_root)
    root = tmp_path / "obs"
    for rel in ("a.xlsx", "b.xlsx"):
        ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
        _evidence(derived, rel, _ir())
    _read_all(world, _ir())
    for rel in ("a.xlsx", "b.xlsx"):
        assert _publish(world, rel, root, _ir()) == "published"
    good_b = _text_path(root, "b.xlsx").read_text(encoding="utf-8")
    _text_path(root, "a.xlsx").unlink()
    _text_path(root, "b.xlsx").write_text("壊れた\n", encoding="utf-8")
    ocr_text.write(ocr_text.tree_dir(root), "gone/old.xlsx", "孤児\n")
    ocr_text.write(ocr_text.tree_dir(root), "kept/still.xlsx", "記録の無い平文\n")

    found = ocr_text_check.check_world(world, observation_root=root)
    assert {key: found[key] for key in ("published", "missing", "broken", "withheld", "orphans", "repaired")} == {
        "published": 2, "missing": 1, "broken": 1, "withheld": 0, "orphans": 2, "repaired": 0}
    repaired = ocr_text_check.check_world(world, observation_root=root, repair=True)
    assert repaired["repaired"] == 4
    assert _text_path(root, "b.xlsx").read_text(encoding="utf-8") == good_b
    assert _text_path(root, "a.xlsx").is_file()
    assert not _text_path(root, "gone/old.xlsx").exists()
    again = ocr_text_check.check_world(world, observation_root=root)
    assert (again["missing"], again["broken"], again["orphans"]) == (0, 0, 0)


def test_text_write_failure_leaves_the_document_unpublished_and_the_next_publication_writes_it(world, tmp_path):
    """平文を書けなければ公開を記録せず、拾い直しの公開で書く（公開済みのまま平文が無い、にならない）。"""
    rel = "d/a.xlsx"
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    blocker = ocr_text.tree_dir(tmp_path) / "d"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("フォルダの場所をふさぐファイル", encoding="utf-8")
    with pytest.raises(OSError):
        _publish(world, rel, tmp_path, _ir())
    assert ocr_documents.needs_publication(world, rel, engine_profile_hash=_PROFILE)
    blocker.unlink()
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    assert "顧客情報変更" in _text_path(tmp_path, rel).read_text(encoding="utf-8")


def test_published_text_is_not_written_back_when_the_current_evidence_has_changed(world, tmp_path):
    """公開済みの文書の平文が消えた後、今の Evidence が別の中身なら、公開の呼び出しは公開の記録から古い平文を作り直さない。"""
    rel = "a.xlsx"
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    path = _text_path(tmp_path, rel)
    path.unlink()                                                    # 取り込みが原本の変更で古い平文を消した

    assert _publish(world, rel, tmp_path, _ir("sha256:" + "b2" * 32)) == "current"
    assert not path.exists()


def test_repair_does_not_restore_the_text_of_a_document_whose_evidence_is_gone(world, tmp_path, monkeypatch, derived):
    """公開の記録が残っていても、今の派生に Evidence が無い（原本が消えた・変わった）文書は欠けに数えず作り直さない。残っている平文は孤児として消す。"""
    monkeypatch.setattr(worlds, "world_dir", lambda _world: tmp_path / "source")
    root = tmp_path / "obs"
    for rel in ("kept.xlsx", "moved.xlsx"):
        ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
        _evidence(derived, rel, _ir())
    _read_all(world, _ir())
    for rel in ("kept.xlsx", "moved.xlsx"):
        assert _publish(world, rel, root, _ir()) == "published"
        _text_path(root, rel).unlink()
    _evidence(derived, "moved.xlsx", None)

    found = ocr_text_check.check_world(world, observation_root=root, repair=True)
    assert (found["missing"], found["orphans"], found["repaired"]) == (1, 0, 1)
    assert _text_path(root, "kept.xlsx").is_file() and not _text_path(root, "moved.xlsx").exists()
    assert ocr_text.rebuild(world, "moved.xlsx", observation_root=root) == "unpublished"
    assert not _text_path(root, "moved.xlsx").exists()

    _evidence(derived, "moved.xlsx", _ir())
    assert _publish(world, "moved.xlsx", root, _ir()) == "current"
    assert _text_path(root, "moved.xlsx").is_file()
    _evidence(derived, "moved.xlsx", _ir("sha256:" + "b2" * 32))
    found = ocr_text_check.check_world(world, observation_root=root, repair=True)
    assert (found["missing"], found["broken"], found["orphans"], found["repaired"]) == (0, 0, 1, 1)
    assert not _text_path(root, "moved.xlsx").exists()


def test_dropping_outdated_texts_waits_for_a_publication_in_flight(world, tmp_path, monkeypatch, derived):
    """公開が古い Evidence を確かめた後・平文を書く前に取り込みが派生を切り替えても、古い平文を消す側は同じ文書の lock を待ち、書かれた古い平文を消す。"""
    rel = "a.xlsx"
    root = tmp_path / "obs"
    monkeypatch.setattr(worlds, "observation_dir", lambda _world, **_kw: root)
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    _evidence(derived, rel, _ir())
    checked, resume, dropped = threading.Event(), threading.Event(), []

    def load_ir(_document):
        checked.set()
        assert resume.wait(10)
        return _ir()

    publisher = threading.Thread(target=lambda: ocr_publish.publish_document(
        {"world": world, "source_rel_path": rel, "engine_profile_hash": _PROFILE}, observation_root=root, load_ir=load_ir))
    publisher.start()
    assert checked.wait(10)
    _evidence(derived, rel, _ir("sha256:" + "b2" * 32))              # 取り込みが派生を新しい中身へ切り替えた
    dropper = threading.Thread(target=lambda: dropped.append(ocr_text_sync.drop_outdated(world, rels=[rel])))
    dropper.start()
    dropper.join(0.3)
    resume.set()
    publisher.join(10)
    dropper.join(10)

    assert dropped == [1]
    assert not _text_path(root, rel).exists()


def test_rebuild_does_not_write_back_a_text_made_from_content_replaced_meanwhile(world, tmp_path, monkeypatch, derived):
    """平文を作った後・Evidence と照らす前に原本の中身が変わって DB も新しい中身になっても、作った古い中身の平文は書かない。"""
    rel = "a.xlsx"
    changed = "sha256:" + "b2" * 32
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, tmp_path, _ir()) == "published"
    _text_path(tmp_path, rel).unlink()
    _evidence(derived, rel, _ir(changed))
    real_render = ocr_text.render

    def render_then_change(*args, **kwargs):
        text = real_render(*args, **kwargs)
        ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel, changed), engine_profile_hash=_PROFILE)   # OCR の展開が新しい中身を積んだ
        return text

    monkeypatch.setattr(ocr_text, "render", render_then_change)
    assert ocr_text.rebuild(world, rel, observation_root=tmp_path) == "unpublished"
    assert not _text_path(tmp_path, rel).exists()


def test_repair_keeps_a_text_published_again_after_the_check_counted_it_as_an_orphan(world, tmp_path, monkeypatch, derived):
    """古い公開の記録と今の Evidence が合わず孤児に数えた後、消す前にワーカーが新しい中身を公開しても、`--repair` はその平文を消さない。"""
    rel = "a.xlsx"
    changed = "sha256:" + "b2" * 32
    root = tmp_path / "obs"
    monkeypatch.setattr(worlds, "world_dir", lambda _world: tmp_path / "source")
    ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
    _read_all(world, _ir())
    assert _publish(world, rel, root, _ir()) == "published"
    _evidence(derived, rel, _ir(changed))
    real_list_texts, republished = ocr_text.list_texts, []

    def republish_then_list(tree):
        if not republished:
            ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel, changed), engine_profile_hash=_PROFILE)
            _read_all(world, _ir(changed), text="新しい画面")
            republished.append(_publish(world, rel, root, _ir(changed)))
        return real_list_texts(tree)

    monkeypatch.setattr(ocr_text, "list_texts", republish_then_list)
    found = ocr_text_check.check_world(world, observation_root=root, repair=True)

    assert republished == ["published"] and found["orphans"] == 1
    assert "新しい画面" in _text_path(root, rel).read_text(encoding="utf-8")


def test_repair_keeps_a_text_of_a_document_published_after_the_check_read_the_records(world, tmp_path, monkeypatch, derived):
    """診断が公開の記録を読んだ後にワーカーが新しい文書を公開しても、`--repair` はその平文を記録の無い孤児として消さない。"""
    rel = "new.xlsx"
    root = tmp_path / "obs"
    monkeypatch.setattr(worlds, "world_dir", lambda _world: tmp_path / "source")
    _evidence(derived, rel, _ir())
    real_list_texts, published = ocr_text.list_texts, []

    def publish_then_list(tree):
        if not published:
            ocr_jobs.enqueue_manifest_jobs(world, _manifest(rel), engine_profile_hash=_PROFILE)
            _read_all(world, _ir())
            published.append(_publish(world, rel, root, _ir()))
        return real_list_texts(tree)

    monkeypatch.setattr(ocr_text, "list_texts", publish_then_list)
    found = ocr_text_check.check_world(world, observation_root=root, repair=True)

    assert published == ["published"] and found["orphans"] == 1
    assert "顧客情報変更" in _text_path(root, rel).read_text(encoding="utf-8")
