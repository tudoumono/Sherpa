"""急ぎの OCR（`store.ocr_rush`）と、ページから選ばれた入力を引く（`ingest.ocr_page_target`）。本物の DB と、文字を決めて書く偽の推論で確かめる。"""
from __future__ import annotations

import json
import os
import uuid

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

from sherpa import store  # noqa: E402
from sherpa.ingest import ai_observation, evidence_ir, ocr_page_target, ocr_publish, ocr_router, ocr_text  # noqa: E402
from sherpa.ingest.derived import publish  # noqa: E402
from sherpa.store import ocr_documents, ocr_jobs, ocr_rush  # noqa: E402
from tests._replace_row import offline_row  # noqa: E402
from tests._scan_pdf import three_page_pdf  # noqa: E402

PROFILE = "sha256:" + "e" * 64
REL = "scan.pdf"


@pytest.fixture(scope="module")
def routed(tmp_path_factory):
    """3 ページの PDF を変換した公開中の ir 層と、その証跡と振り分けの一覧。"""
    tmp = tmp_path_factory.mktemp("rush")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
        patch.setenv("SHERPA_MD_WORKERS", "1")
        patch.delenv("SHERPA_OCR_ENABLED", raising=False)
        patch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
        three_page_pdf(tmp / "src" / REL)
        assert publish.build_derived(tmp / "src", tmp / "out" / "md", row=offline_row("w"))["converted"] == 1
    ir_root = tmp / "out" / "ir"
    ir = evidence_ir.read_json_file(ir_root / f"{REL}.evidence.json")
    return ir_root, ir, ocr_page_target.page_target_in(ir_root, REL, 1).manifest


@pytest.fixture
def world():
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    name = "test-ocr-rush-" + uuid.uuid4().hex
    yield name
    ocr_jobs.purge_world(name, row=offline_row(name, kind="delete"))


def _ids(routed, page: int) -> list[str]:
    target = ocr_page_target.page_target_in(routed[0], REL, page)
    assert target.status == ocr_page_target.FOUND
    return [item.route_input_id for item in target.decisions]


def _rush(world, routed, page: int, seconds: float = 60) -> list[dict]:
    return ocr_rush.request_rush(world, routed[2], _ids(routed, page), engine_profile_hash=PROFILE, rush_seconds=seconds)


def _read_next(world: str, ir) -> str | None:
    """次の仕事を 1 件取り、入力の名前を文字にした観測で完了する。取った入力の名前を返す。"""
    leased = ocr_jobs.lease_next("worker", lease_seconds=60, world=world, engine_profile_hash=PROFILE)
    if leased is None:
        return None
    route_id, route = leased["route_input_id"], leased["route_input"]
    observation_set = ai_observation.build(
        ir=ir, provider="paddleocr", model="m", execution_mode="local", prompt_schema_version="v1",
        preprocessing_profile="p", raw_response=route_id,
        inputs=[{"input_id": route_id, "target_evidence_id": route["target_evidence_id"],
                 "asset_sha256": route.get("asset_sha256") or "sha256:" + "d" * 64, "media_type": "image/png",
                 "input_kind": route["input_kind"], "render_profile": route.get("page_render")}],
        observations=[{"input_id": route_id, "kind": "ocr_text", "text": "読んだ " + route_id, "confidence": 0.9,
                       "searchable": True, "use_for_answer": True}],
    )
    assert ocr_jobs.complete_job(
        leased["id"], leased["lease_token"], observation_set_hash=observation_set.observation_set_hash,
        result_payload=json.loads(ai_observation.to_json_str(observation_set)),
    ) is not None
    return route_id


def _rows(world: str) -> dict[str, dict]:
    with ocr_jobs._connect() as connection:
        return {row["route_input_id"]: row for row in connection.execute(
            "SELECT * FROM ocr_jobs WHERE world=%s", (world,)).fetchall()}


def _change_seq(world: str) -> int:
    with ocr_jobs._connect() as connection:
        return connection.execute(
            "SELECT change_seq FROM ocr_documents WHERE world=%s AND source_rel_path=%s", (world, REL),
        ).fetchone()["change_seq"]


def _set(world: str, route_id: str, sql: str) -> None:
    with ocr_jobs._connect() as connection:
        connection.execute(f"UPDATE ocr_jobs SET {sql} WHERE world=%s AND route_input_id=%s", (world, route_id))


def test_page_lookup_finds_the_selected_input_or_says_why_not(routed, tmp_path):
    ir_root = routed[0]
    assert [item.input_kind for item in ocr_page_target.page_target_in(ir_root, REL, 1).decisions] == ["asset"]
    assert [item.input_kind for item in ocr_page_target.page_target_in(ir_root, REL, 2).decisions] == ["page_render"]
    for page in (3, 9):
        assert ocr_page_target.page_target_in(ir_root, REL, page).status == ocr_page_target.NO_TARGET
    assert ocr_page_target.page_target_in(ir_root, "other.pdf", 1).status == ocr_page_target.ROUTE_MISSING

    raw = json.loads((ir_root / f"{REL}.ocr_route.json").read_text(encoding="utf-8"))
    (tmp_path / f"{REL}.ocr_route.json").write_text(json.dumps({**raw, "router_profile": "old"}), encoding="utf-8")
    assert ocr_page_target.page_target_in(tmp_path, REL, 1).status == ocr_page_target.ROUTE_OUTDATED
    (tmp_path / f"{REL}.ocr_route.json").write_text("{", encoding="utf-8")
    assert ocr_page_target.page_target_in(tmp_path, REL, 1).status == ocr_page_target.ROUTE_UNREADABLE
    with pytest.raises(ValueError):
        ocr_page_target.page_target_in(ir_root, REL, 0)


def test_rushed_page_is_read_before_higher_priority_work_and_its_text_is_returned(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE, priority_bonus=50)
    page1 = _ids(routed, 1)
    _set(world, page1[0], "priority=0")
    seq = _change_seq(world)

    assert [row["status"] for row in _rush(world, routed, 1)] == ["queued"]
    assert _change_seq(world) == seq
    assert _read_next(world, routed[1]) == page1[0]

    result = ocr_rush.rush_results(world, routed[2], page1, engine_profile_hash=PROFILE)
    assert result[0]["status"] == "succeeded"
    assert [line["text"] for line in result[0]["lines"]] == ["読んだ " + page1[0]]


def test_expired_rush_returns_to_priority_order_and_a_new_request_rushes_it_again(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    page1, page2 = _ids(routed, 1), _ids(routed, 2)
    _set(world, page1[0], "priority=0")
    _rush(world, routed, 1)
    _set(world, page1[0], "rush_until=now() - interval '1 second'")
    assert _read_next(world, routed[1]) == page2[0]

    _set(world, page2[0], "status='queued', attempts=0, lease_token=NULL, lease_expires_at=NULL, priority=500")
    _rush(world, routed, 1)
    assert _read_next(world, routed[1]) == page1[0]


def test_only_retryable_failures_are_queued_again(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    page1, page2 = _ids(routed, 1), _ids(routed, 2)
    _set(world, page1[0], "status='failed', attempts=3, error_code='timeout', finished_at=now()")
    _set(world, page2[0], "status='failed', attempts=1, error_code='engine_resource_exhausted', finished_at=now()")
    seq = _change_seq(world)

    assert [row["status"] for row in _rush(world, routed, 1)] == ["queued"]
    assert _change_seq(world) == seq + 1
    rows = _rows(world)
    assert rows[page1[0]]["attempts"] == 0 and rows[page1[0]]["error_code"] is None

    again = _rush(world, routed, 2)
    assert [(row["status"], row["error_code"]) for row in again] == [("failed", "engine_resource_exhausted")]
    assert _change_seq(world) == seq + 1 and _rows(world)[page2[0]]["rush_until"] is None


def test_repeated_requests_keep_one_row_and_the_first_request_order(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    page1, page2 = _ids(routed, 1), _ids(routed, 2)
    _rush(world, routed, 1, seconds=30)
    _set(world, page1[0], "rush_at=rush_at - interval '1 second'")
    _rush(world, routed, 2)
    first = _rows(world)[page1[0]]
    _rush(world, routed, 1, seconds=120)

    rows = _rows(world)
    assert len(rows) == 2
    assert rows[page1[0]]["rush_at"] == first["rush_at"] and rows[page1[0]]["rush_until"] > first["rush_until"]
    assert [_read_next(world, routed[1]), _read_next(world, routed[1])] == [page1[0], page2[0]]


def test_succeeded_input_is_returned_without_writing(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    page1 = _ids(routed, 1)
    _rush(world, routed, 1)
    _read_next(world, routed[1])
    before = _rows(world)[page1[0]]

    result = _rush(world, routed, 1)
    after = _rows(world)[page1[0]]
    assert result[0]["status"] == "succeeded" and result[0]["lines"]
    assert (after["updated_at"], after["rush_until"], after["rush_at"]) == (
        before["updated_at"], before["rush_until"], before["rush_at"])


def test_request_without_a_row_enqueues_once_and_its_text_is_published_with_the_rest(world, routed, tmp_path):
    page1, page2 = _ids(routed, 1), _ids(routed, 2)
    assert [row["status"] for row in _rush(world, routed, 1)] == ["queued"]
    assert _change_seq(world) == 1
    assert _read_next(world, routed[1]) == page1[0]

    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    assert sorted(_rows(world)) == sorted(page1 + page2)
    assert _read_next(world, routed[1]) == page2[0]
    assert _read_next(world, routed[1]) is None

    assert ocr_documents.needs_publication(world, REL, engine_profile_hash=PROFILE)
    assert ocr_publish.publish_document(
        {"world": world, "source_rel_path": REL, "engine_profile_hash": PROFILE},
        observation_root=tmp_path, load_ir=lambda _document: routed[1],
    ) == "published"
    with ocr_jobs._connect() as connection:
        hashes = [row["result_observation_set_hash"] for row in connection.execute(
            "SELECT result_observation_set_hash FROM ocr_jobs WHERE world=%s AND route_input_id = ANY(%s) AND status='succeeded'",
            (world, page1 + page2)).fetchall()]
    assert len(hashes) == len(page1 + page2)
    header = ocr_text.read_header(ocr_text.document_path(ocr_text.tree_dir(tmp_path), REL))
    assert header["published"] == ocr_text.publication_hash([{"result_observation_set_hash": h} for h in hashes])


def test_rows_of_another_content_are_reported_missing(world, routed):
    page1 = _ids(routed, 1)
    other = ocr_router.OCRRouteManifest(**{**routed[2].__dict__, "source_content_hash": "sha256:" + "1" * 64})
    assert ocr_rush.rush_results(world, other, page1, engine_profile_hash=PROFILE)[0]["status"] == ocr_rush.MISSING
    with pytest.raises(ValueError):
        ocr_rush.request_rush(world, routed[2], ["not-selected"], engine_profile_hash=PROFILE, rush_seconds=10)


def test_rush_pending_sees_only_leaseable_rows_within_the_deadline(world, routed):
    profile = "sha256:" + uuid.uuid4().hex + uuid.uuid4().hex
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=profile)
    page1 = _ids(routed, 1)
    assert not ocr_rush.rush_pending(engine_profile_hash=profile)
    ocr_rush.request_rush(world, routed[2], page1, engine_profile_hash=profile, rush_seconds=60)
    assert ocr_rush.rush_pending(engine_profile_hash=profile)
    _set(world, page1[0], "available_at=now() + interval '1 hour'")
    assert not ocr_rush.rush_pending(engine_profile_hash=profile)
    _set(world, page1[0], "available_at=now(), rush_until=now() - interval '1 second'")
    assert not ocr_rush.rush_pending(engine_profile_hash=profile)


def test_concurrent_requests_for_a_missing_row_leave_one_row_and_one_change(world, routed):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _i: _rush(world, routed, 1), range(4)))
    assert all(result[0]["status"] == "queued" for result in results)
    assert sorted(_rows(world)) == _ids(routed, 1)
    assert _change_seq(world) == 1


def test_row_whose_final_lease_expired_is_not_queued_again_by_a_rush(world, routed):
    ocr_jobs.enqueue_manifest_jobs(world, routed[2], engine_profile_hash=PROFILE)
    page1 = _ids(routed, 1)
    _set(world, page1[0], "status='leased', attempts=3, error_code='timeout', lease_token='t', "
                          "lease_expires_at=now() - interval '1 second'")
    ocr_jobs.lease_next("worker", lease_seconds=60, world=world, engine_profile_hash=PROFILE)
    row = _rows(world)[page1[0]]
    assert (row["status"], row["error_code"]) == ("failed", "lease_expired")
    assert "timeout" in row["error_detail"]

    assert [(item["status"], item["error_code"]) for item in _rush(world, routed, 1)] == [("failed", "lease_expired")]
