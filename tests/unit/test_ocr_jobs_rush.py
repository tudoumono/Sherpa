"""急ぎの行（rush_until が先の行）が、取り出しで優先度より先に取られること。本物の DB で確かめる。"""
from __future__ import annotations

import uuid

import pytest
from psycopg.types.json import Json

from sherpa import store
from sherpa.store import ocr_jobs
from tests._replace_row import offline_row


def _init_or_skip() -> None:
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")


@pytest.fixture
def world():
    _init_or_skip()
    name = "test-ocr-rush-" + uuid.uuid4().hex
    yield name
    ocr_jobs.purge_world(name, row=offline_row(name, kind="delete"))


def _insert(
    world: str, route: str, *, priority: int = 0, status: str = "queued", attempts: int = 0,
    rush: str | None = None, rush_at: str = "now()", available: str = "now()",
) -> None:
    """`rush` は急ぎの期限の式（例 "now() + interval '1 minute'"）。None は急ぎでない。"""
    rush_until = rush or "NULL"
    rush_at_sql = rush_at if rush else "NULL"
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_jobs (world, source_rel_path, source_content_hash, route_manifest_hash, "
            "route_input_id, route_input, engine_profile_hash, priority, status, attempts, available_at, "
            f"rush_until, rush_at) VALUES (%s,'a.pdf',%s,%s,%s,%s,%s,%s,%s,%s,{available},{rush_until},{rush_at_sql})",
            (
                world, "sha256:" + "b" * 64, "sha256:" + "c" * 64, route,
                Json({"route_input_id": route, "status": "selected"}), "sha256:" + "e" * 64,
                priority, status, attempts,
            ),
        )


def _lease(world: str) -> str | None:
    job = ocr_jobs.lease_next("worker", lease_seconds=60, world=world)
    return None if job is None else job["route_input_id"]


def test_rush_row_is_taken_before_higher_priority_rows(world):
    _insert(world, "high", priority=200)
    _insert(world, "rush", priority=0, rush="now() + interval '1 minute'")
    assert _lease(world) == "rush"
    assert _lease(world) == "high"


def test_two_rush_rows_are_taken_in_the_order_they_were_requested(world):
    _insert(world, "later", rush="now() + interval '1 minute'", rush_at="now()")
    _insert(world, "earlier", rush="now() + interval '1 minute'", rush_at="now() - interval '5 seconds'")
    _insert(world, "high", priority=200)
    assert [_lease(world), _lease(world), _lease(world)] == ["earlier", "later", "high"]


def test_expired_rush_row_returns_to_priority_order_and_is_kept(world):
    _insert(world, "high", priority=200)
    _insert(world, "expired", priority=100, rush="now() - interval '1 second'")
    assert [_lease(world), _lease(world)] == ["high", "expired"]
    with ocr_jobs._connect() as connection:
        row = connection.execute(
            "SELECT status, rush_until FROM ocr_jobs WHERE world=%s AND route_input_id='expired'", (world,),
        ).fetchone()
    assert row["status"] == "leased" and row["rush_until"] is not None


def test_rush_rows_that_cannot_be_leased_are_not_taken(world):
    soon = "now() + interval '1 minute'"
    _insert(world, "done", status="succeeded", rush=soon)
    _insert(world, "failed", status="failed", rush=soon)
    _insert(world, "later", rush=soon, available="now() + interval '1 hour'")
    _insert(world, "exhausted", attempts=3, rush=soon)
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_jobs (world, source_rel_path, source_content_hash, route_manifest_hash, "
            "route_input_id, route_input, engine_profile_hash, status, attempts, lease_owner, lease_token, "
            "lease_expires_at, rush_until, rush_at) VALUES (%s,'a.pdf',%s,%s,'live',%s,%s,'leased',1,'w','t',"
            "now() + interval '1 hour', now() + interval '1 minute', now())",
            (world, "sha256:" + "b" * 64, "sha256:" + "c" * 64,
             Json({"route_input_id": "live", "status": "selected"}), "sha256:" + "e" * 64),
        )
    _insert(world, "plain", priority=0)
    assert _lease(world) == "plain"
    assert _lease(world) is None
