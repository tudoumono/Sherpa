"""既存の更新経路でも、待機中の検索データを変更しない。"""
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from sherpa import store
from sherpa.ingest import background, jobs
from sherpa.publication import binding, state, updates


@pytest.fixture
def managed():
    store.init_schema()
    world = "sample_" + uuid4().hex
    data = dict(world=world, live=dict(state.new_slot("A", {}), status="ready"),
                standby=dict(state.new_slot("B", {}), status="ready"), mode="auto", busy=False, revision=1)
    with store._connect() as c:
        c.execute("INSERT INTO public.search_publications(world,state) VALUES(%s,%s)", (world, Jsonb(data)))
    try:
        yield world, data
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM public.search_publications WHERE world=%s", (world,))


def test_queued_rebuild_and_registry_changes_cannot_wipe_a_slot(managed):
    world, data = managed
    for op in ("rerun", "rag_regenerate_rules", "delete", "rebind"):
        with pytest.raises(HTTPException, match="検索データの公開"):
            jobs.run_job(op, world, {}, 1)
    assert state.read(world) == data


def test_manual_update_rejected_before_queue(managed):
    world, data = managed
    data["mode"] = "manual"
    with store._connect() as c:
        c.execute("UPDATE public.search_publications SET state=%s WHERE world=%s", (Jsonb(data), world))
    with pytest.raises(HTTPException, match="検索データの公開"):
        background.submit(world, "refresh", "example")


def test_failed_sync_leaves_publication_and_standby_unchanged(managed):
    world, data = managed

    def fail():
        assert binding.current(world) == data["live"]
        with pytest.raises(HTTPException):
            with state.locked(world):
                pytest.fail("処理中に公開状態を変更できてしまう")
        return {"status": "failed"}

    assert updates.run(world, "refresh", fail)["status"] == "failed"
    assert binding.current(world) is None
    assert state.read(world) == data
