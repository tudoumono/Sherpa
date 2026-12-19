"""使い捨ての ES・Neo4j・PostgreSQL で検索データを往復する。"""
import os
from uuid import uuid4

import pytest
from test_ext_api import _as_admin, _db, client  # noqa: F401

from sherpa import app_version, embed_config, embed_request, store
from sherpa.ingest import background, ingest_worker
from sherpa.ingest.runs import full_run
from sherpa.publication import answers, binding, state


@pytest.mark.slow
@pytest.mark.skipif(os.getenv("SHERPA_PUBLICATION_ISOLATED") != "1", reason="専用の一時検索基盤でのみ実行")
def test_round_trip(tmp_path, monkeypatch, request):
    for name in ("DERIVED", "OBSERVATION"):
        monkeypatch.setenv(f"SHERPA_{name}_DIR", str(tmp_path / name))
    monkeypatch.delenv("SHERPA_DISABLE_EMBED", raising=False)
    model = {"model": "first", "dim": 32, "provider": "ollama", "url": "http://127.0.0.1:11434"}
    original = embed_config.cfg

    def config(*args, **kwargs):
        if binding.current():
            return original(*args, **kwargs)
        return dict(model, parallel=1)

    monkeypatch.setattr(embed_config, "cfg", config)
    monkeypatch.setattr(embed_config, "ollama_embed_dim", lambda *a, **kw: kw["index_dim"])
    monkeypatch.setattr(embed_request, "_send_batch", lambda batch, c, deadline: [[0.1]*c["dim"] for _ in batch])
    world = "pub" + uuid4().hex[:10]
    root = tmp_path / "original"
    root.mkdir()
    (root / "sample.txt").write_text("test sample document")
    for name in ("STABLE", "REMOVED", "CHANGED"):
        (root / f"{name}.cbl").write_text(
            f"       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {name}.\n"
            "       PROCEDURE DIVISION.\n           STOP RUN.\n")
    for name in ("removed", "changed"):
        (root / f"{name}.txt").write_text("test sample document")
    def cleanup():
        state.clear(world)
        store.delete_world_row(world)

    store.upsert_world(world, str(root))
    request.addfinalizer(cleanup)
    url = "/admin/publication/" + world

    def perform(action, **body):
        view = client.get(url).json()
        res = client.post(url, json=dict(action=action, token=view["token"], **body))
        assert res.status_code == 200, (res.text, view["blocked"], view["live"])
        return res.json()

    with _as_admin() as actor:
        assert full_run.run(world, created_by=actor)["status"].startswith("auto_published")
        assert client.get(url).json()["live"]["model"] == "first"
        model.update(model="second", dim=64)
        with answers.execution(world):
            built = perform("build")
            assert binding.current(world)["slot"] == "A"
            response = client.post(url, json=dict(action="switch", token=built["token"]))
            assert response.status_code == 409
            assert binding.current(world)["slot"] == "A"
        assert not built["blocked"], built["blocked"]
        assert perform("search", slot="B", query="sample")["results"]
        assert perform("switch")["live"]["model"] == "second"
        from sherpa.es import missing_vectors
        original_count = missing_vectors.count_missing_vectors
        with monkeypatch.context() as patch:
            for count in (1, None):
                patch.setattr(missing_vectors, "count_missing_vectors", lambda w: count)
                blocked = client.get(url).json()
                assert blocked["blocked"]
                assert client.post(url, json=dict(action="switch", token=blocked["token"])).status_code == 409
                assert client.get(url).json()["live"]["slot"] == "B"
        assert missing_vectors.count_missing_vectors is original_count
        assert perform("switch")["live"]["model"] == "first"
        assert perform("switch")["live"]["slot"] == "B"
        (root / "another.txt").write_text("another example")
        background.submit(world, "refresh", "{}")
        assert ingest_worker.process_one("test-worker", app_version.current())
        refreshed = client.get(url).json()
        assert refreshed["changes"]["counts"]["added"] == 1
        assert refreshed["live_changes"]["counts"]["added"] == 0
        assert perform("refresh")["live"]["slot"] == "B"
        assert perform("switch")["live"]["model"] == "first"
        assert perform("delete")["standby"] is None
        assert perform("search", slot="A", query="sample")["results"]
        assert (root / "sample.txt").is_file()
        assert perform("mode", mode="auto")["mode"] == "auto"
        assert perform("build")["live"]["slot"] == "B"
        assert perform("delete")["standby"] is None
        assert perform("search", slot="B", query="sample")["results"]
        assert (root / "sample.txt").is_file()
        _check_partial_search(root, world)


def _check_partial_search(root, world):
    from neo4j import GraphDatabase

    from sherpa import scope_sel
    from sherpa.es import search
    from sherpa.ingest.world_neo4j import read_unresolved, resolve_world_entity

    with GraphDatabase.driver(os.environ["NEO4J_URI"]) as driver, driver.session() as session:
        with answers.execution(world):
            hits, error = search.search(world, "sample", scope_paths=scope_sel.ALL, vector=False)
            assert not error and {"sample.txt", "removed.txt", "changed.txt"} <= {hit["doc_id"] for hit in hits}
            for name in ("STABLE", "REMOVED", "CHANGED"):
                assert resolve_world_entity(session, name, world, scope_sel.ALL)
        (root / "removed.txt").unlink()
        (root / "changed.txt").write_text("new content")
        (root / "REMOVED.cbl").unlink()
        (root / "CHANGED.cbl").write_text("new content")
        with answers.execution(world):
            for vector in (False, True):
                hits, error = search.search(world, "sample", scope_paths=scope_sel.ALL, vector=vector)
                assert not error
                paths = {hit["doc_id"] for hit in hits}
                assert "sample.txt" in paths
                assert paths.isdisjoint({"REMOVED.cbl", "CHANGED.cbl", "removed.txt", "changed.txt"})
            assert read_unresolved(session, world, ["STABLE"], scope_sel.ALL)["available"]
            assert resolve_world_entity(session, "STABLE", world, scope_sel.ALL)
            for name in ("REMOVED", "CHANGED"):
                assert not resolve_world_entity(session, name, world, scope_sel.ALL)
