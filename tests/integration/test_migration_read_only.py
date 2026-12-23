"""公開中の原本と PostgreSQL の読み取り専用照合を使い捨て DB で確認する。"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from scripts.migration.check_publication import compare
from sherpa import migration_check as m, store
from sherpa.publication import manifest, recheck, state


@contextmanager
def _registered(tmp_path):
    if "sherpa_test_run_" not in psycopg.conninfo.conninfo_to_dict(store._dsn()).get("dbname", ""):
        pytest.skip("使い捨てテスト DB が必要です")
    world = "migration" + uuid.uuid4().hex[:8]
    try:
        yield world, _prepare(world, tmp_path)
    finally:
        with store._connect() as c:
            c.execute("DELETE FROM documents WHERE version=%s", (world,))
            c.execute("DELETE FROM public.search_publications WHERE world=%s", (world,))
        store.delete_world_row(world)


def _prepare(world, tmp_path):
    root = tmp_path.resolve() / "original"
    root.mkdir()
    (root / "demo.txt").write_text("abc")
    store.upsert_world(world, str(root))
    sig, files, access = manifest.scan(world)
    store.set_world_sig(world, sig, manifest={k: v[:3] for k, v in files.items()})
    live = dict(state.new_slot("A", {}), status="ready", sig=sig, access=access)
    with store._connect() as c:
        c.execute("INSERT INTO public.search_publications(world,state) VALUES (%s,%s)",
                  (world, Jsonb(dict(world=world, live=live, revision=0, busy=False, mode="important"))))
        state._save_files(c, world, live, files)
        c.execute("INSERT INTO documents(version,name,status) VALUES (%s,'demo.txt','indexed')", (world,))
    return root


@pytest.mark.slow
def test_read_only_migration_in_subprocess(tmp_path):
    with _registered(tmp_path) as (world, _):
        original = state.read(world)
        _check_subprocess(tmp_path, world)
        assert state.read(world) == original


def _check_subprocess(tmp_path, world):
    env = tmp_path / "test.env"
    env.write_text("SHERPA_DISABLE_EMBED=1\n")
    code = """
from scripts.migration import check_publication
from sherpa import migration_check as m
m.indices._index_meta_read = lambda *a, **kw: (None, True)
m.world_neo4j_meta.check_graph_counts = lambda *a, counts: counts.update(nodes=1, edges=0)
result = check_publication.main()
from sherpa.store import db
with m.binding.select("sample", {"slot": "B"}), db._connect() as c:
    assert c.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
    assert c.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "30s"
    assert m.binding.schema("sample") in c.execute("SHOW search_path").fetchone()["search_path"]
raise SystemExit(result)
"""
    proc = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2],
                          env=dict(os.environ, JSON="1", BEFORE="", SHERPA_ENV_FILE=str(env)),
                          capture_output=True, text=True, timeout=20)
    assert proc.returncode == 1, proc.stderr
    result = json.loads(proc.stdout)[world]
    assert result["Elasticsearch"][0] == "未確認"
    assert result["資料台帳"][:2] == ["一致", 1]
    assert result["原本の内容と状態"] == ["一致", 1]
    assert result["Neo4j"][0] == "一致"


@pytest.mark.slow
def test_copy_recheck_and_edit(tmp_path, monkeypatch):
    with _registered(tmp_path) as (world, root):
        sig = state.read(world)["live"]["sig"]
        monkeypatch.setattr(m.indices, "_index_meta_read",
                            lambda *a, **kw: ({"content_sig": sig, "doc_count": 1}, False))
        monkeypatch.setattr(m.indices, "count", lambda w: 1)
        monkeypatch.setattr(m.world_neo4j_meta, "check_graph_counts",
                            lambda *a, counts: counts.update(nodes=1, edges=0))
        before = {world: m.inspect_world(world)}
        assert all(v[0] == m.OK for v in before[world].values())
        copy = shutil.copytree(root, root.parent / "copy")
        (copy / "extra").mkdir()
        shutil.copyfile(copy / "demo.txt", copy / "extra" / "demo.txt")
        store.upsert_world(world, str(copy))
        copied = m.inspect_world(world)
        assert copied["原本の内容と状態"][0] == "要再照合"
        assert not compare({world: copied}, before)
        with state.locked(world, initialize=False) as (c, data):
            token = recheck.current_context(world, data)["token"]
            recheck._verify_and_save(c, world, data, "system", token, [])
        after = m.inspect_world(world)
        assert all(v[0] == m.OK for v in after.values())
        assert after["公開先"][2] != before[world]["公開先"][2]
        assert not compare({world: after}, before)
        (copy / "demo.txt").write_text("xyz")
        edited = m.inspect_world(world)
        assert edited["原本の内容と状態"][0] == m.FAILED
        assert (world, "原本の内容と状態") in compare({world: edited}, before)


@pytest.mark.slow
def test_cleanup_on_failure(tmp_path):
    with pytest.raises(RuntimeError, match="interrupted"):
        with _registered(tmp_path) as (world, _):
            raise RuntimeError("interrupted")
    assert not store.get_world(world)
    assert not store.list_documents(world)
    assert not state.read(world)
    with store._connect() as c:
        assert not c.execute("SELECT 1 FROM public.search_publication_files WHERE world=%s", (world,)).fetchone()
