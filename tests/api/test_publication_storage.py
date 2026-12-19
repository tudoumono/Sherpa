"""B の設定参照と構築中断時の削除を確認する。"""
from uuid import uuid4

import pytest
from psycopg import sql

from sherpa import store
from sherpa.ingest import resolve_settings
from sherpa.publication import binding, runtime, storage


@pytest.fixture
def world(tmp_path):
    store.init_schema()
    world = "sample_" + uuid4().hex
    store.upsert_world(world, str(tmp_path))
    try:
        yield world
    finally:
        with store._connect() as c:
            c.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(binding.schema(world))))
        store.delete_world_row(world)


def test_secondary_uses_shared_settings_and_own_applied_signature(world):
    storage.prepare(world)
    settings = {"copy_paths": ["common"], "path_aliases": {}, "name_rules": [], "corrections": {"links": []}}
    store.set_resolve_settings(world, settings)
    with binding.select(world, {"slot": "B"}):
        with store._connect() as c:
            c.execute("UPDATE worlds SET resolve_applied_sig='b' WHERE world_id=%s", (world,))
            assert resolve_settings.load(world, c) == settings
        assert resolve_settings.load(world) == settings
        for row in (store.get_world(world), store.get_world_status_row(world)):
            assert row["resolve_settings"] == settings
            assert row["resolve_applied_sig"] == "b"
    assert store.get_world(world)["resolve_applied_sig"] is None


def test_delete_interrupted_build_before_schema_creation(world):
    store.set_world_sig(world, "a")
    slot = {"slot": "B", "status": "failed"}
    runtime.delete(world, slot)
    with store._connect() as c:
        c.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(binding.schema(world))))
    with pytest.raises(RuntimeError, match="台帳が不完全"):
        runtime.delete(world, slot)
    assert store.get_world(world)["last_sig"] == "a"
