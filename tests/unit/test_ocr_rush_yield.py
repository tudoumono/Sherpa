"""展開の回が、急ぎがあると文書の区切りで止まって譲り、続きから終えること。本物の DB で確かめる。"""
from __future__ import annotations

import os
import uuid

os.environ.setdefault("SHERPA_USE_FIXTURES", "1")

import pytest  # noqa: E402

from sherpa import store  # noqa: E402
from sherpa.ingest import evidence_ir, ocr_page_target, ocr_router, ocr_worker  # noqa: E402
from sherpa.ingest.derived import publish  # noqa: E402
from sherpa.store import ocr_jobs, ocr_refresh_runs, ocr_rush  # noqa: E402
from tests._replace_row import offline_row  # noqa: E402
from tests._scan_pdf import three_page_pdf  # noqa: E402

PROFILE = "sha256:" + "e" * 64
GENERATION = "a" * 64
# 根の直下のファイルと下のフォルダが混ざり、名前の大小と歩く順が食い違う配置
DOCS = ("scan.pdf", "z.pdf", "b/x/scan.pdf", "sub/scan.pdf")


@pytest.fixture(scope="module")
def generation_root(tmp_path_factory):
    """同じ 3 ページの PDF を 4 つの場所に置いた公開中の ir 層（証跡と振り分けの一覧）。"""
    tmp = tmp_path_factory.mktemp("yield")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("SHERPA_MCP_ARMS", "ooxml,pdf_text")
        patch.setenv("SHERPA_MD_WORKERS", "1")
        patch.delenv("SHERPA_OCR_ENABLED", raising=False)
        patch.setattr("sherpa.store.get_system_settings", lambda **kw: {"ocr_enabled": True})
        three_page_pdf(tmp / "src" / "scan.pdf")
        publish.build_derived(tmp / "src", tmp / "out" / "md", row=offline_row("w"))
    ir = evidence_ir.read_json_file(tmp / "out" / "ir" / "scan.pdf.evidence.json")
    assets = ocr_router.inventory_assets(tmp / "out" / "rag" / "scan.pdf.assets")
    root = tmp / "generation"
    for rel in DOCS:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / f"{rel}.evidence.json").write_text(evidence_ir.to_json_str(ir), encoding="utf-8")
        ocr_router.write_json_atomic(root / f"{rel}.ocr_route.json",
                                     ocr_router.build_manifest(ir, source_rel_path=rel, assets=assets))
    return root


@pytest.fixture
def world(monkeypatch):
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    name = "test-ocr-yield-" + uuid.uuid4().hex
    monkeypatch.setattr(ocr_worker.ocr_switch, "enabled", lambda *a, **kw: True)
    monkeypatch.setattr(ocr_worker.ocr_priority, "context_for", lambda _world: ocr_worker.ocr_priority.WorldContext())
    monkeypatch.setattr(ocr_worker.ocr_switch, "lease_refresh_run",
                        lambda *a, **kw: ocr_refresh_runs.lease_refresh_run(*a, **kw, world=name))
    yield name
    ocr_jobs.purge_world(name, row=offline_row(name, kind="delete"))


def _refresh(root, yield_to_rush=None):
    return ocr_worker.run_refresh_once(
        "worker", engine_profile_hash=PROFILE, canonical_is_current=lambda _w, _g: True,
        resolve_generation_root=lambda _w, _g: root, yield_to_rush=yield_to_rush,
    )


def _state(world: str) -> tuple:
    with ocr_jobs._connect() as connection:
        jobs = connection.execute(
            "SELECT source_rel_path, route_input_id, priority, status, attempts FROM ocr_jobs WHERE world=%s "
            "ORDER BY source_rel_path, route_input_id", (world,)).fetchall()
        documents = connection.execute(
            "SELECT source_rel_path, change_seq FROM ocr_documents WHERE world=%s ORDER BY source_rel_path",
            (world,)).fetchall()
        run = connection.execute(
            "SELECT status, attempts, manifests_processed, jobs_enqueued FROM ocr_refresh_runs WHERE world=%s",
            (world,)).fetchone()
    return [tuple(row.values()) for row in jobs], [tuple(row.values()) for row in documents], tuple(run.values())


def test_refresh_without_rush_never_yields(world, generation_root):
    ocr_refresh_runs.enqueue_refresh_run(world, GENERATION, PROFILE)
    checks = []
    result = _refresh(generation_root, lambda: checks.append(1) or False)
    assert (result.status, result.manifests_processed) == ("refresh_completed", len(DOCS))
    assert len(checks) == len(DOCS)


def test_rush_raised_during_refresh_is_read_before_the_refresh_ends(world, generation_root):
    baseline = "test-ocr-yield-base-" + uuid.uuid4().hex
    try:
        ocr_refresh_runs.enqueue_refresh_run(baseline, GENERATION, PROFILE)
        leased = ocr_refresh_runs.lease_refresh_run("worker", lease_seconds=90, world=baseline)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ocr_worker.ocr_switch, "lease_refresh_run", lambda *a, **kw: leased)
            assert _refresh(generation_root).status == "refresh_completed"
        expected = _state(baseline)
    finally:
        ocr_jobs.purge_world(baseline, row=offline_row(baseline, kind="delete"))

    ocr_refresh_runs.enqueue_refresh_run(world, GENERATION, PROFILE)
    target = ocr_page_target.page_target_in(generation_root, DOCS[0], 1)
    ids = [item.route_input_id for item in target.decisions]

    def raise_rush_once() -> bool:
        if not raise_rush_once.done:
            raise_rush_once.done = True
            ocr_rush.request_rush(world, target.manifest, ids, engine_profile_hash=PROFILE, rush_seconds=60)
        return ocr_rush.rush_pending(engine_profile_hash=PROFILE)
    raise_rush_once.done = False

    first = _refresh(generation_root, raise_rush_once)
    assert (first.status, first.manifests_processed) == ("yielded", 1)
    leased = ocr_jobs.lease_next("worker", lease_seconds=60, world=world, engine_profile_hash=PROFILE)
    assert (leased["source_rel_path"], leased["route_input_id"]) == (DOCS[0], ids[0])
    with ocr_jobs._connect() as connection:
        connection.execute("UPDATE ocr_jobs SET status='queued', attempts=0, lease_token=NULL, lease_expires_at=NULL, "
                           "rush_until=NULL, rush_at=NULL WHERE id=%s", (leased["id"],))

    second = _refresh(generation_root, raise_rush_once)
    assert (second.status, second.manifests_processed) == ("refresh_completed", len(DOCS) - 1)
    assert _state(world) == expected


def test_publication_sweep_leaves_the_rest_when_rush_is_waiting(monkeypatch):
    documents = [{"world": "w", "source_rel_path": f"{index}.pdf"} for index in range(3)]
    monkeypatch.setattr(ocr_worker.ocr_documents, "list_unpublished_documents", lambda **_kw: documents)
    published = []
    ocr_worker._publish_unpublished(published.append, PROFILE, lambda: True)
    assert published == documents[:1]
    published.clear()
    ocr_worker._publish_unpublished(published.append, PROFILE, None)
    assert published == documents
