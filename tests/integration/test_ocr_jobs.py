from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
import uuid

import pytest
from psycopg.types.json import Json

from sherpa import store
from sherpa.ingest import ai_observation, evidence_ir as IR, ocr_publish, ocr_router, ocr_text
from sherpa.store import ocr_documents, ocr_jobs, ocr_refresh_runs
from tests._replace_row import offline_row


def _init_or_skip():
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")


def _status_counts(world: str) -> Counter:
    """その資料フォルダの仕事の行の、状態ごとの数。"""
    with ocr_jobs._connect() as connection:
        rows = connection.execute(
            "SELECT status, count(*) AS count FROM ocr_jobs WHERE world=%s GROUP BY status", (world,),
        ).fetchall()
    return Counter({str(row["status"]): int(row["count"]) for row in rows})


def _route(route_input_id: str) -> dict:
    return {
        "route_input_id": route_input_id,
        "target_evidence_id": "picture-1",
        "input_kind": "asset",
        "status": "selected",
        "reason_code": "evidence_raster_asset",
        "priority": 100,
        "asset_sha256": "sha256:" + "d" * 64,
        "asset_rel_path": "asset.png",
        "media_type": "image/png",
    }


def _enqueue(**fields):
    """仕事の行を 1 つ積み、その文書の状態の行を作るか変わった回数を進める。"""
    ocr_jobs._ensure()
    with ocr_jobs._connect() as connection:
        row = ocr_jobs._insert_job(connection, ocr_jobs._job_values(**fields), 0, 3)
        row.pop("_inserted")
        connection.execute(
            "INSERT INTO ocr_documents AS doc (world, source_rel_path, source_content_hash, engine_profile_hash) "
            "VALUES (%s,%s,%s,%s) ON CONFLICT (world, source_rel_path) DO UPDATE SET change_seq=doc.change_seq+1",
            (row["world"], row["source_rel_path"], row["source_content_hash"], row["engine_profile_hash"]),
        )
        return row


def test_ocr_job_lease_token_idempotence_retry_and_world_cache():
    _init_or_skip()
    world = "test-ocr-" + uuid.uuid4().hex
    common = {
        "world": world,
        "source_rel_path": "sub/design.xlsx",
        "source_content_hash": "sha256:" + "b" * 64,
        "route_manifest_hash": "sha256:" + "c" * 64,
        "route_input": _route("route-1"),
        "engine_profile_hash": "sha256:" + "e" * 64,
    }
    try:
        first = _enqueue(**common)
        duplicate = _enqueue(**common)
        assert duplicate["id"] == first["id"]

        leased = ocr_jobs.lease_next("worker-a", lease_seconds=60, world=world)
        assert leased["status"] == "leased" and leased["attempts"] == 1
        assert ocr_jobs.complete_job(
            leased["id"], "wrong-token", observation_set_hash="sha256:" + "f" * 64, result_payload={},
        ) is None

        retried = ocr_jobs.fail_job(
            leased["id"], leased["lease_token"], error_code="timeout", retryable=True, retry_delay_seconds=0,
        )
        assert retried["status"] == "queued"
        leased_again = ocr_jobs.lease_next("worker-b", lease_seconds=60, world=world)
        assert leased_again["attempts"] == 2 and leased_again["lease_token"] != leased["lease_token"]
        cache_first = ocr_jobs.put_cached_result_for_lease(
            leased_again["id"], leased_again["lease_token"], world, "sha256:" + "1" * 64, "sha256:" + "e" * 64,
            {"schema": "ocr-engine-lines-v1", "observations": [{"text": "first"}]},
        )
        cache_second = ocr_jobs.put_cached_result_for_lease(
            leased_again["id"], leased_again["lease_token"], world, "sha256:" + "1" * 64, "sha256:" + "e" * 64,
            {"schema": "ocr-engine-lines-v1", "observations": [{"text": "second"}]},
        )
        assert cache_first["result_hash"] == cache_second["result_hash"]
        assert cache_second["result_payload"]["observations"][0]["text"] == "first"
        completed = ocr_jobs.complete_job(
            leased_again["id"], leased_again["lease_token"], observation_set_hash="sha256:" + "f" * 64,
            result_payload={"schema_version": "ai-observation-set-v1alpha2"},
        )
        assert completed["status"] == "succeeded"

        assert _status_counts(world)["succeeded"] == 1
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_identical_content_at_different_paths_keeps_one_job_per_path():
    _init_or_skip()
    world = "test-ocr-copies-" + uuid.uuid4().hex
    common = {
        "world": world,
        "source_content_hash": "sha256:" + "b" * 64,
        "route_manifest_hash": "sha256:" + "c" * 64,
        "route_input": _route("route-1"),
        "engine_profile_hash": "sha256:" + "e" * 64,
    }
    try:
        first = _enqueue(source_rel_path="a/design.xlsx", **common)
        copy = _enqueue(source_rel_path="b/design.xlsx", **common)
        again = _enqueue(source_rel_path="a/design.xlsx", **common)

        assert copy["id"] != first["id"] and copy["source_rel_path"] == "b/design.xlsx"
        assert again["id"] == first["id"]
        assert _status_counts(world)["queued"] == 2
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_schema_recreates_an_old_shape_ocr_jobs_table():
    """資料フォルダ全体の世代の欄を持つ古い形の ocr_jobs は、今のスキーマを当てると中身ごと作り直され、展開の回の行も消える。"""
    _init_or_skip()
    schema = "test_ocr_old_" + uuid.uuid4().hex[:12]
    with ocr_jobs._connect() as connection:
        connection.execute(f"CREATE SCHEMA {schema}")
        connection.execute(f"SET LOCAL search_path TO {schema}")
        connection.execute(
            "CREATE TABLE ocr_jobs (id BIGSERIAL PRIMARY KEY, world TEXT NOT NULL, "
            "canonical_generation_id TEXT NOT NULL, artifact_published BOOLEAN NOT NULL DEFAULT false)")
        connection.execute("INSERT INTO ocr_jobs (world, canonical_generation_id) VALUES ('w', %s)", ("a" * 64,))
        connection.execute("CREATE TABLE ocr_refresh_runs (id BIGSERIAL PRIMARY KEY, world TEXT NOT NULL, status TEXT NOT NULL)")
        connection.execute("INSERT INTO ocr_refresh_runs (world, status) VALUES ('w', 'completed')")
        for _ in range(2):
            for statement in (item for item in store.db._SCHEMA if "ocr_jobs" in item):
                connection.execute(statement)
        columns = {row["column_name"] for row in connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name='ocr_jobs'",
            (schema,)).fetchall()}
        remaining = connection.execute("SELECT count(*) AS n FROM ocr_jobs").fetchone()["n"]
        runs_left = connection.execute("SELECT count(*) AS n FROM ocr_refresh_runs").fetchone()["n"]
        indexes = {row["indexname"] for row in connection.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname=%s AND tablename='ocr_jobs'", (schema,)).fetchall()}
        connection.execute(f"DROP SCHEMA {schema} CASCADE")
    assert "canonical_generation_id" not in columns and "artifact_published" not in columns
    assert {"source_content_hash", "cache_input_fingerprint"} <= columns
    assert remaining == 0 and runs_left == 0               # 完了済みの展開の回が残ると、仕事が二度と展開されない
    assert {"ocr_jobs_dispatch_key", "ocr_jobs_document", "ocr_jobs_leaseable"} <= indexes


def test_schema_recreates_an_old_shape_ocr_documents_table():
    """反映を扱った時刻の欄を持つ古い形の ocr_documents は、今のスキーマを当てると中身ごと作り直され、展開の回の行も消える。今の形は 2 回当てても残る。"""
    _init_or_skip()
    schema = "test_ocr_old_" + uuid.uuid4().hex[:12]
    with ocr_jobs._connect() as connection:
        connection.execute(f"CREATE SCHEMA {schema}")
        connection.execute(f"SET LOCAL search_path TO {schema}")
        connection.execute(
            "CREATE TABLE ocr_documents (world TEXT NOT NULL, source_rel_path TEXT NOT NULL, reflected_hash TEXT, "
            "reflected_at TIMESTAMPTZ, PRIMARY KEY (world, source_rel_path))")
        connection.execute("INSERT INTO ocr_documents (world, source_rel_path) VALUES ('w', 'a.xlsx')")
        connection.execute("CREATE TABLE ocr_refresh_runs (id BIGSERIAL PRIMARY KEY, world TEXT NOT NULL, status TEXT NOT NULL)")
        connection.execute("INSERT INTO ocr_refresh_runs (world, status) VALUES ('w', 'completed')")
        statements = [item for item in store.db._SCHEMA if "ocr_documents" in item]
        for statement in statements:
            connection.execute(statement)
        connection.execute("INSERT INTO ocr_documents (world, source_rel_path) VALUES ('w', 'b.xlsx')")
        for statement in statements:
            connection.execute(statement)
        columns = {row["column_name"] for row in connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name='ocr_documents'",
            (schema,)).fetchall()}
        kept = [row["source_rel_path"] for row in connection.execute("SELECT source_rel_path FROM ocr_documents").fetchall()]
        runs_left = connection.execute("SELECT count(*) AS n FROM ocr_refresh_runs").fetchone()["n"]
        connection.execute(f"DROP SCHEMA {schema} CASCADE")
    assert "reflected_at" not in columns and {"published_hash", "change_seq"} <= columns
    assert kept == ["b.xlsx"] and runs_left == 0


def test_ocr_refresh_run_lease_progress_and_world_purge():
    _init_or_skip()
    world = "test-ocr-refresh-" + uuid.uuid4().hex
    generation = "a" * 64
    profile = "sha256:" + "e" * 64
    try:
        queued = ocr_refresh_runs.enqueue_refresh_run(world, generation, profile)
        duplicate = ocr_refresh_runs.enqueue_refresh_run(world, generation, profile)
        assert duplicate["id"] == queued["id"]

        leased = ocr_refresh_runs.lease_refresh_run("worker-a", lease_seconds=60, world=world)
        assert leased["id"] == queued["id"] and leased["status"] == "leased"
        assert ocr_refresh_runs.update_refresh_run_progress(
            leased["id"], leased["lease_token"], cursor_rel_path="sub/a.xlsx.ocr_route.json",
            selected_delta=2, excluded_delta=1, failed_binding_delta=0, jobs_delta=2, lease_seconds=60,
        ) is True
        completed = ocr_refresh_runs.complete_refresh_run(leased["id"], leased["lease_token"])
        assert completed["status"] == "completed"
        assert (completed["manifests_processed"], completed["selected_count"], completed["jobs_enqueued"]) == (1, 2, 2)
    finally:
        removed = ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))
        assert removed["refresh_runs"] == 1


def test_refresh_run_pause_repeated_does_not_consume_attempts_and_keeps_cursor():
    """切による停止を何度繰り返しても再試行回数を使い切らず、cursor を保ったまま残りを再開できる。"""
    _init_or_skip()
    world = "test-ocr-pause-" + uuid.uuid4().hex
    generation, profile = "a" * 64, "sha256:" + "e" * 64
    try:
        queued = ocr_refresh_runs.enqueue_refresh_run(world, generation, profile)
        for _ in range(queued["max_attempts"] + 2):
            leased = ocr_refresh_runs.lease_refresh_run("worker-a", lease_seconds=60, world=world)
            assert leased is not None and leased["id"] == queued["id"]
            assert ocr_refresh_runs.update_refresh_run_progress(
                leased["id"], leased["lease_token"], cursor_rel_path="sub/a.xlsx.ocr_route.json",
                selected_delta=1, excluded_delta=0, failed_binding_delta=0, jobs_delta=1, lease_seconds=60,
            ) is True
            paused = ocr_refresh_runs.pause_refresh_run(
                leased["id"], leased["lease_token"], error_code="ocr_stopping", error_detail="switched off")
            assert paused["status"] == "queued" and paused["attempts"] == 0
            assert paused["cursor_rel_path"] == "sub/a.xlsx.ocr_route.json" and paused["finished_at"] is None
        resumed = ocr_refresh_runs.lease_refresh_run("worker-a", lease_seconds=60, world=world)
        assert resumed["cursor_rel_path"] == "sub/a.xlsx.ocr_route.json"
        assert ocr_refresh_runs.complete_refresh_run(resumed["id"], resumed["lease_token"])["status"] == "completed"
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_refresh_run_pause_after_lease_expired_still_returns_the_attempt():
    """lease の期限が切れた直後の停止でも再試行回数を戻す（繰り返しても failed にならない）。"""
    _init_or_skip()
    world = "test-ocr-pause-expired-" + uuid.uuid4().hex
    generation, profile = "a" * 64, "sha256:" + "e" * 64
    try:
        queued = ocr_refresh_runs.enqueue_refresh_run(world, generation, profile)
        for _ in range(queued["max_attempts"] + 2):
            leased = ocr_refresh_runs.lease_refresh_run("worker-a", lease_seconds=60, world=world)
            assert leased is not None
            with ocr_jobs._connect() as connection:
                connection.execute(
                    "UPDATE ocr_refresh_runs SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (leased["id"],))
            paused = ocr_refresh_runs.pause_refresh_run(
                leased["id"], leased["lease_token"], error_code="ocr_stopping", error_detail="switched off")
            assert paused["status"] == "queued" and paused["attempts"] == 0
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_publication_ignores_work_that_cannot_progress_from_persisted_state():
    _init_or_skip()
    world = "test-ocr-terminal-" + uuid.uuid4().hex
    profile = "sha256:" + "e" * 64
    try:
        succeeded = _enqueue(
            world=world, source_rel_path="done.png",
            source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
            route_input=_route("done"), engine_profile_hash=profile,
        )
        dead = _enqueue(
            world=world, source_rel_path="dead.png",
            source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
            route_input=_route("dead"), engine_profile_hash=profile,
        )
        _enqueue(
            world=world, source_rel_path="done.png",
            source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
            route_input=_route("old"), engine_profile_hash="sha256:" + "d" * 64,
        )
        with ocr_jobs._connect() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET status='succeeded', result_observation_set_hash=%s, result_payload=%s "
                "WHERE id=%s",
                ("sha256:" + "f" * 64, Json({"schema_version": "ai-observation-set-v1alpha2"}), succeeded["id"]),
            )
            connection.execute(
                "UPDATE ocr_jobs SET status='leased', attempts=max_attempts, lease_owner='gone', "
                "lease_token='expired', lease_expires_at=now()-interval '1 minute' WHERE id=%s",
                (dead["id"],),
            )

        for rel in ("done.png", "dead.png"):                       # 別の設定の queued は今の設定の公開を止めない
            assert ocr_documents.needs_publication(world, rel, engine_profile_hash=profile), rel
        assert {"done.png", "dead.png"} <= {
            row["source_rel_path"] for row in ocr_documents.list_unpublished_documents(
                engine_profile_hash=profile, limit=1000) if row["world"] == world
        }
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_publication_waits_while_queued_or_leased_work_can_progress():
    _init_or_skip()
    world = "test-ocr-progressable-" + uuid.uuid4().hex
    profile = "sha256:" + "e" * 64
    try:
        succeeded = _enqueue(
            world=world, source_rel_path="doc.png",
            source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
            route_input=_route("done"), engine_profile_hash=profile,
        )
        pending = _enqueue(
            world=world, source_rel_path="doc.png",
            source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
            route_input=_route("pending"), engine_profile_hash=profile,
        )
        with ocr_jobs._connect() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET status='succeeded', result_observation_set_hash=%s, result_payload=%s "
                "WHERE id=%s",
                ("sha256:" + "f" * 64, Json({"schema_version": "ai-observation-set-v1alpha2"}), succeeded["id"]),
            )

        assert not ocr_documents.needs_publication(world, "doc.png", engine_profile_hash=profile)
        with ocr_jobs._connect() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET status='leased', attempts=max_attempts, lease_owner='live', "
                "lease_token='live', lease_expires_at=now()+interval '1 minute' WHERE id=%s",
                (pending["id"],),
            )
        assert not ocr_documents.needs_publication(world, "doc.png", engine_profile_hash=profile)
        with ocr_jobs._connect() as connection:
            connection.execute(
                "UPDATE ocr_jobs SET attempts=1, lease_expires_at=now()-interval '1 minute' WHERE id=%s",
                (pending["id"],),
            )
        assert not ocr_documents.needs_publication(world, "doc.png", engine_profile_hash=profile)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def _world_rows(world: str) -> int:
    with ocr_jobs._connect() as c:
        return sum(c.execute(f"SELECT count(*) AS n FROM {t} WHERE world=%s", (world,)).fetchone()["n"]
                   for t in ("ocr_jobs", "ocr_documents", "ocr_result_cache", "ocr_refresh_runs"))


def _enqueue_one(world: str) -> None:
    _enqueue(
        world=world, source_rel_path="sub/design.xlsx",
        source_content_hash="sha256:" + "b" * 64, route_manifest_hash="sha256:" + "c" * 64,
        route_input=_route("route-1"), engine_profile_hash="sha256:" + "e" * 64,
    )
    leased = ocr_jobs.lease_next("worker", lease_seconds=60, world=world)
    ocr_jobs.put_cached_result_for_lease(
        leased["id"], leased["lease_token"], world, "sha256:" + "1" * 64, "sha256:" + "e" * 64,
        {"schema": "ocr-engine-lines-v1", "observations": [{"text": "secret"}]},
    )


def test_world_wipe_removes_ocr_rows_and_failure_keeps_them_for_retry(monkeypatch, tmp_path):
    """資料フォルダの削除（wipe）で OCR の本文（job/cache）も消える。消去に失敗したら例外で止まり行は残る。"""
    from sherpa.ingest import wipe

    _init_or_skip()
    world = "test-ocr-wipe-" + uuid.uuid4().hex
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "obs"))
    obs = tmp_path / "obs" / world
    obs.mkdir(parents=True)
    (obs / "secret.xlsx.ocr.md").write_text("secret", encoding="utf-8")
    try:
        _enqueue_one(world)
        import shutil
        real_rmtree = shutil.rmtree

        def _rm_boom(*_a, **_k):
            raise OSError("rm fault")

        monkeypatch.setattr(shutil, "rmtree", _rm_boom)       # 観測の削除が失敗したら OCR の行は残る（再試行できる）
        with pytest.raises(OSError, match="rm fault"):
            wipe.wipe_locked(world, reflect=False, row=offline_row(world, kind="delete"))
        monkeypatch.setattr(shutil, "rmtree", real_rmtree)
        assert _world_rows(world)
        assert obs.exists()

        real_purge = ocr_jobs.purge_world

        def _boom(_world, *, row):
            raise RuntimeError("pg fault")

        monkeypatch.setattr(ocr_jobs, "purge_world", _boom)
        with pytest.raises(RuntimeError, match="pg fault"):
            wipe.wipe_locked(world, reflect=False, row=offline_row(world, kind="delete"))
        assert _world_rows(world)

        monkeypatch.setattr(ocr_jobs, "purge_world", real_purge)
        obs.mkdir(exist_ok=True)
        wipe.wipe_locked(world, reflect=False, row=offline_row(world, kind="delete"))
        assert not _world_rows(world)
        assert not obs.exists()
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_refresh_enqueue_after_world_purge_leaves_no_job():
    """削除（purge_world）の後に refresh が job を積もうとしても、run 行が無いので何も残らない。"""
    from types import SimpleNamespace

    _init_or_skip()
    world = "test-ocr-race-" + uuid.uuid4().hex
    gen, profile = "a" * 64, "sha256:" + "e" * 64
    manifest = SimpleNamespace(
        source_rel_path="a.xlsx", source_content_hash="sha256:" + "b" * 64,
        route_manifest_hash="sha256:" + "c" * 64, decisions=[],
    )
    try:
        ocr_refresh_runs.enqueue_refresh_run(world, gen, profile)
        run = ocr_refresh_runs.lease_refresh_run("w", lease_seconds=60, world=world)
        with ocr_jobs._connect() as c:
            c.execute("UPDATE ocr_refresh_runs SET lease_expires_at=now()-interval '1 second' WHERE id=%s", (run["id"],))
        assert ocr_jobs.enqueue_manifest_jobs(                                    # 期限切れの lease では積まない
            world, manifest, engine_profile_hash=profile, refresh_run=(run["id"], run["lease_token"])) is None
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))
        assert ocr_jobs.enqueue_manifest_jobs(
            world, manifest, engine_profile_hash=profile, refresh_run=(run["id"], run["lease_token"])) is None
        assert not _world_rows(world)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_world_wipe_refuses_overlapping_observation_dir_before_deleting_anything(monkeypatch, tmp_path):
    """観測の置き場が登録 root（読み取り専用の原本）と重なる設定（別の綴り＝symlink 別名・祖先を含む）では、
    削除は何も消さずに止まり、原本も OCR の行も残る。"""
    from sherpa.ingest import wipe

    _init_or_skip()
    world = "ocroverlap" + uuid.uuid4().hex[:8]
    obs_base = tmp_path / "obs"
    obs_base.mkdir()
    target = obs_base / world                         # 観測の置き場 {base}/{world}
    target.mkdir()
    (target / "original.txt").write_text("source", encoding="utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(target)                          # 同じ実体の別の綴り（大文字小文字違いの FS と同じ同一性の問題）
    parent_alias = tmp_path / "parent-alias"
    parent_alias.symlink_to(tmp_path)                 # 観測の置き場の祖先を指す登録 root
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(obs_base))
    try:
        _enqueue_one(world)
        for root in (alias, parent_alias):
            store.upsert_world(world, str(root))
            with pytest.raises(ValueError):
                wipe.wipe_locked(world, reflect=False, row=offline_row(world, kind="delete"))
            assert (target / "original.txt").read_text(encoding="utf-8") == "source"
            assert _world_rows(world)                 # 検証は何かを消す前＝OCR の行も残る
        not_dir = obs_base / (world + "f")             # 通常のファイルは対象にできない（何も消さずに拒否）
        not_dir.write_text("x", encoding="utf-8")
        store.upsert_world(world + "f", str(tmp_path / "elsewhere"))
        with pytest.raises(ValueError):
            wipe.wipe_locked(world + "f", reflect=False, row=offline_row(world + "f", kind="delete"))
        assert not_dir.exists()
    finally:
        store.delete_world_row(world)
        store.delete_world_row(world + "f")
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


# ---- 文書ごとの仕事の行と公開 ----

_PROFILE = "sha256:" + "e" * 64
_ASSET = "sha256:" + "22" * 32


def _doc_ir(content_hash: str) -> IR.EvidenceIR:
    locator = IR.Locator(part="xl/drawings/drawing1.xml", sheet="対象")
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


def _doc_manifest(rel: str, content_hash: str, selected: list[str], *, excluded=(), priority: int = 100):
    decisions = [ocr_router.OCRRouteDecision(
        route_input_id=route_id, target_evidence_id="pic1", input_kind="asset", status="selected",
        reason_code="evidence_raster_asset", priority=priority, asset_sha256=_ASSET, asset_rel_path="a.png",
        media_type="image/png") for route_id in selected]
    decisions += [ocr_router.OCRRouteDecision(
        route_input_id=route_id, target_evidence_id="pic1", input_kind="asset", status="excluded",
        reason_code="unsupported_image_format", priority=0) for route_id in excluded]
    return ocr_router.OCRRouteManifest(
        schema_version=ocr_router.OCR_ROUTE_SCHEMA_VERSION, router_profile=ocr_router.OCR_ROUTER_PROFILE,
        source_rel_path=rel, source_content_hash=content_hash, decisions=decisions,
        route_manifest_hash="sha256:" + "c" * 64,
    )


def _complete_next(world: str, irs: dict) -> dict:
    """次の仕事を 1 件取り、その入力の文字を読んだ観測で完了する。"""
    leased = ocr_jobs.lease_next("worker", lease_seconds=60, world=world, engine_profile_hash=_PROFILE)
    assert leased is not None
    route_id = leased["route_input_id"]
    observation_set = ai_observation.build(
        ir=irs[leased["source_rel_path"]], provider="paddleocr", model="m", execution_mode="local",
        prompt_schema_version="v1", preprocessing_profile="p", raw_response=route_id,
        inputs=[{"input_id": route_id, "target_evidence_id": "pic1", "asset_sha256": _ASSET,
                 "media_type": "image/png", "input_kind": "asset"}],
        observations=[{"input_id": route_id, "kind": "ocr_text", "text": "読んだ文字 " + route_id,
                       "confidence": 0.9, "searchable": True, "use_for_answer": True}],
    )
    completed = ocr_jobs.complete_job(
        leased["id"], leased["lease_token"], observation_set_hash=observation_set.observation_set_hash,
        result_payload=json.loads(ai_observation.to_json_str(observation_set)),
    )
    assert completed is not None
    return completed


def _publish_if_needed(world: str, rel: str, root, irs: dict) -> str | None:
    if not ocr_documents.needs_publication(world, rel, engine_profile_hash=_PROFILE):
        return None
    return ocr_publish.publish_document(
        {"world": world, "source_rel_path": rel, "engine_profile_hash": _PROFILE},
        observation_root=root, load_ir=lambda document: irs[document["source_rel_path"]],
    )


def _observed_inputs(root, rel: str) -> list[str]:
    """公開した grep 用の平文に出ている入力（`_complete_next` が読んだことにした文字の末尾の入力の ID）。"""
    path = ocr_text.document_path(ocr_text.tree_dir(root), rel)
    if not path.exists():
        return []
    return sorted(line.rsplit(" ", 1)[1] for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("読んだ文字 "))


def _doc_rows(world: str, rel: str) -> list[dict]:
    with ocr_jobs._connect() as connection:
        return connection.execute(
            "SELECT id, route_input_id, source_content_hash, status, attempts FROM ocr_jobs "
            "WHERE world=%s AND source_rel_path=%s ORDER BY id", (world, rel)).fetchall()


def test_document_is_published_when_its_own_jobs_finish_while_another_document_is_pending(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-publish-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32), "b.xlsx": _doc_ir("sha256:" + "b1" * 32)}
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", irs["a.xlsx"].source.content_hash, ["r1", "r2"]),
                                       engine_profile_hash=_PROFILE)
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("b.xlsx", irs["b.xlsx"].source.content_hash, ["r1"],
                                                            priority=200), engine_profile_hash=_PROFILE)
        assert _complete_next(world, irs)["source_rel_path"] == "b.xlsx"

        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) is None        # A の仕事は残っている
        assert _publish_if_needed(world, "b.xlsx", tmp_path, irs) == "published"
        assert _observed_inputs(tmp_path, "b.xlsx") == ["r1"]
        assert _observed_inputs(tmp_path, "a.xlsx") == []
        assert not ocr_documents.needs_publication(world, "b.xlsx", engine_profile_hash=_PROFILE)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_expanding_a_changed_document_replaces_only_its_rows():
    _init_or_skip()
    world = "test-ocr-doc-change-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32), "b.xlsx": _doc_ir("sha256:" + "b1" * 32)}
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", irs["a.xlsx"].source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("b.xlsx", irs["b.xlsx"].source.content_hash, ["r1"],
                                                            priority=200), engine_profile_hash=_PROFILE)
        _complete_next(world, irs)
        old_a, before_b = _doc_rows(world, "a.xlsx"), _doc_rows(world, "b.xlsx")

        changed = "sha256:" + "a2" * 32
        rows = ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", changed, ["r1"]), engine_profile_hash=_PROFILE)

        new_a = _doc_rows(world, "a.xlsx")
        assert [row["id"] for row in rows] == [row["id"] for row in new_a]
        assert [(row["source_content_hash"], row["status"]) for row in new_a] == [(changed, "queued")]
        assert old_a[0]["id"] not in {row["id"] for row in new_a}
        assert _doc_rows(world, "b.xlsx") == before_b                          # ほかの文書は何も変わらない
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_unselected_input_is_removed_and_the_document_is_published_again(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-unselect-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32)}
    content = irs["a.xlsx"].source.content_hash
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", content, ["r1", "r2"]), engine_profile_hash=_PROFILE)
        _complete_next(world, irs)
        _complete_next(world, irs)
        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) == "published"
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1", "r2"]

        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", content, ["r1"], excluded=["r2"]),
                                       engine_profile_hash=_PROFILE)

        assert [row["route_input_id"] for row in _doc_rows(world, "a.xlsx")] == ["r1"]
        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) == "published"   # 仕事が残っていなくても公開し直す
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1"]
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_rows_changed_during_publication_are_not_marked_published_and_publish_again(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-race-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32)}
    content = irs["a.xlsx"].source.content_hash
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", content, ["r1"]), engine_profile_hash=_PROFILE)
        _complete_next(world, irs)

        def load_ir_while_rows_change(document):
            ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", content, ["r1", "r2"]),
                                           engine_profile_hash=_PROFILE)
            return irs[document["source_rel_path"]]

        assert ocr_publish.publish_document(
            {"world": world, "source_rel_path": "a.xlsx", "engine_profile_hash": _PROFILE},
            observation_root=tmp_path, load_ir=load_ir_while_rows_change,
        ) == "superseded"
        _complete_next(world, irs)
        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) == "published"
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1", "r2"]
        assert not ocr_documents.needs_publication(world, "a.xlsx", engine_profile_hash=_PROFILE)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_live_leased_row_survives_expansion_and_is_removed_after_it_ends_stale(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-leased-" + uuid.uuid4().hex
    old_ir, new_ir = _doc_ir("sha256:" + "a1" * 32), _doc_ir("sha256:" + "a2" * 32)
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", old_ir.source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        leased = ocr_jobs.lease_next("worker-old", lease_seconds=60, world=world, engine_profile_hash=_PROFILE)

        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", new_ir.source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        statuses = {row["id"]: row["status"] for row in _doc_rows(world, "a.xlsx")}
        assert statuses[leased["id"]] == "leased" and sorted(statuses.values()) == ["leased", "queued"]

        stale = ocr_jobs.mark_stale(leased["id"], leased["lease_token"])           # 読み終えたワーカーが古い扱いにする
        assert (stale["status"], stale["error_code"]) == ("stale", "stale_document")
        _complete_next(world, {"a.xlsx": new_ir})
        assert _publish_if_needed(world, "a.xlsx", tmp_path, {"a.xlsx": new_ir}) == "published"
        assert [row["source_content_hash"] for row in _doc_rows(world, "a.xlsx")] == [new_ir.source.content_hash]
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def _evidence_gone(_document):
    raise FileNotFoundError("evidence missing")


def test_document_without_evidence_keeps_its_observations_and_is_not_recorded(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-gone-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32)}
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", irs["a.xlsx"].source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        _complete_next(world, irs)
        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) == "published"
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1"]
        with ocr_jobs._connect() as connection:
            connection.execute("UPDATE ocr_documents SET change_seq=change_seq+1 WHERE world=%s", (world,))

        assert ocr_publish.publish_document(
            {"world": world, "source_rel_path": "a.xlsx", "engine_profile_hash": _PROFILE},
            observation_root=tmp_path, load_ir=_evidence_gone,
        ) == "stale"
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1"]                    # 前に書いた観測は残る
        assert ocr_documents.needs_publication(world, "a.xlsx", engine_profile_hash=_PROFILE)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_document_published_after_its_evidence_returns_with_the_same_content(tmp_path):
    _init_or_skip()
    world = "test-ocr-doc-back-" + uuid.uuid4().hex
    irs = {"a.xlsx": _doc_ir("sha256:" + "a1" * 32)}
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", irs["a.xlsx"].source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        _complete_next(world, irs)
        document = {"world": world, "source_rel_path": "a.xlsx", "engine_profile_hash": _PROFILE}
        assert ocr_publish.publish_document(document, observation_root=tmp_path, load_ir=_evidence_gone) == "stale"
        assert _observed_inputs(tmp_path, "a.xlsx") == []

        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", irs["a.xlsx"].source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)          # 同じ中身で戻った＝change_seq は進まない
        assert _publish_if_needed(world, "a.xlsx", tmp_path, irs) == "published"
        assert _observed_inputs(tmp_path, "a.xlsx") == ["r1"]
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_documents_with_a_changed_source_do_not_block_the_idle_sweep(tmp_path):
    """証跡が無い・中身のハッシュが合わない文書が拾い直しの上限より多くても、後ろの公開できる文書が手すきのときに公開される。"""
    _init_or_skip()
    world = "test-ocr-doc-sweep-" + uuid.uuid4().hex
    profile = "sha256:" + uuid.uuid4().hex * 2
    stale_rels = [f"stale/{index:02d}.xlsx" for index in range(12)]
    irs = {rel: _doc_ir("sha256:" + "b2" * 32) for rel in stale_rels}       # 公開中の証跡は展開の後に変わった
    irs["good.xlsx"] = _doc_ir("sha256:" + "c1" * 32)
    try:
        for rel in [*stale_rels, "good.xlsx"]:
            content = "sha256:" + ("b1" * 32 if rel in stale_rels else "c1" * 32)
            ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest(rel, content, []), engine_profile_hash=profile)
        gone = set(stale_rels[::2])                                             # 半分は証跡が無い

        def load_ir(document):
            if document["source_rel_path"] in gone:
                raise FileNotFoundError("evidence missing")
            return irs[document["source_rel_path"]]

        for _ in range(3):
            for candidate in ocr_documents.list_unpublished_documents(engine_profile_hash=profile, limit=10):
                assert ocr_publish.publish_document(candidate, observation_root=tmp_path, load_ir=load_ir) in {
                    "stale", "published"}
        assert not ocr_documents.needs_publication(world, "good.xlsx", engine_profile_hash=profile)
        assert all(ocr_documents.needs_publication(world, rel, engine_profile_hash=profile) for rel in stale_rels)
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_superseded_publication_keeps_the_succeeded_row_of_the_new_content(tmp_path):
    """公開の途中で文書の中身が新しくなり、新しい中身の成功の行ができても、先に材料を読んだ公開はその行を消さない。"""
    _init_or_skip()
    world = "test-ocr-doc-newer-" + uuid.uuid4().hex
    old_ir, new_ir = _doc_ir("sha256:" + "a1" * 32), _doc_ir("sha256:" + "a2" * 32)
    try:
        ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", old_ir.source.content_hash, ["r1"]),
                                       engine_profile_hash=_PROFILE)
        _complete_next(world, {"a.xlsx": old_ir})

        def load_ir_while_content_changes(_document):
            ocr_jobs.enqueue_manifest_jobs(world, _doc_manifest("a.xlsx", new_ir.source.content_hash, ["r1"]),
                                           engine_profile_hash=_PROFILE)
            _complete_next(world, {"a.xlsx": new_ir})
            return old_ir

        assert ocr_publish.publish_document(
            {"world": world, "source_rel_path": "a.xlsx", "engine_profile_hash": _PROFILE},
            observation_root=tmp_path, load_ir=load_ir_while_content_changes,
        ) == "superseded"
        assert [(row["source_content_hash"], row["status"]) for row in _doc_rows(world, "a.xlsx")] == [
            (new_ir.source.content_hash, "succeeded")]
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))


def test_result_cache_is_not_pruned_while_jobs_of_the_same_profile_are_waiting_or_being_read():
    """待ち・読んでいる途中の仕事がある間は、どの仕事の行からも指されていない取り置きも消さない。仕事が終われば消える。"""
    _init_or_skip()
    world = "test-ocr-prune-" + uuid.uuid4().hex
    profile = "sha256:" + "e" * 64
    common = {"world": world, "source_rel_path": "a.xlsx", "source_content_hash": "sha256:" + "b" * 64,
              "route_manifest_hash": "sha256:" + "c" * 64, "route_input": _route("route-1"), "engine_profile_hash": profile}
    try:
        _enqueue(**common)
        with ocr_jobs._connect() as connection:
            connection.execute(
                "INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload, "
                "last_used_at) VALUES (%s,%s,%s,%s,'{}'::jsonb, now() - interval '1 hour')",
                (world, "sha256:" + "0" * 64, profile, "sha256:" + "1" * 64))
        assert ocr_jobs.prune_result_cache(world, used_before=datetime.now(timezone.utc)) == 0          # 待ち
        leased = ocr_jobs.lease_next("worker-a", lease_seconds=60, world=world)
        assert ocr_jobs.prune_result_cache(world, used_before=datetime.now(timezone.utc)) == 0          # 読んでいる途中
        assert ocr_jobs.complete_job(leased["id"], leased["lease_token"], observation_set_hash="sha256:" + "f" * 64,
                                     result_payload={"observations": []}) is not None
        assert ocr_jobs.prune_result_cache(world, used_before=datetime.now(timezone.utc)) == 1          # 全部終わった
    finally:
        ocr_jobs.purge_world(world, row=offline_row(world, kind="delete"))
