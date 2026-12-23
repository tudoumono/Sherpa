"""Neo4j の故障の間も全文検索が使え続け、直った後に「更新」と「グラフのみ再構築」が自力で回復することを確かめる。

本物の PostgreSQL・Elasticsearch・Neo4j と、間に挟んだ中継（`_neo4j_fault_proxy`）で故障を起こす。
"""
import threading
import time
import uuid

import pytest
from _neo4j_fault_proxy import FaultProxy
from _world_registry import register_test_world
from fastapi import BackgroundTasks

from sherpa import app_version, ops_search_checks, scope_sel, store, worlds
from sherpa.es import search as es_search
from sherpa.ingest import background, graph_rebuild, ingest_worker, world_neo4j
from sherpa.publication import binding, sources
from sherpa.publication import state as publication_state
from sherpa.routers.world_admin import run_summary
from sherpa.store import db, replace_rows

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_PROGRAM = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {}.\n       PROCEDURE DIVISION.\n           {}\n"


class Folder:
    """使い捨ての資料フォルダ 1 つと、Neo4j への中継。"""

    def __init__(self, world, root, proxy, env):
        self.world, self.root, self.proxy, self.env = world, root, proxy, env

    def refresh(self):
        background.submit(self.world, "refresh", "{}")
        assert ingest_worker.process_one("outage-test", app_version.current())
        return self.summary()

    def rebuild(self):
        """公開中の検索データを、今の原本でのグラフの再構築まで許して作り直す（管理画面の「グラフのみ再構築」）。"""
        tasks = BackgroundTasks()
        graph_rebuild.start(self.world, "outage-test", tasks, publication_state.read(self.world)["live"]["id"])
        for task in tasks.tasks:
            task.func(*task.args, **task.kwargs)
        return graph_rebuild.latest(self.world)

    def summary(self):
        return run_summary._ingest_summary(self.world, store.get_world(self.world), run_summary._run_state(self.world))

    def rows(self):
        with db._connect() as c:
            return [r["items"] for r in
                    c.execute("SELECT items FROM ingest_replacements WHERE world=%s", (self.world,)).fetchall()]

    def hits(self, word):
        return len(es_search.search(self.world, word, scope_paths=scope_sel.ALL, vector=False)[0])

    def graph_usable(self):
        """回答側がグラフを使えるか（使えない扱いのとき `graph_excluded` は None）。"""
        live = publication_state.read(self.world)["live"]
        with binding.select(self.world, live), sources.checking(self.world):
            return sources.graph_excluded(self.world) is not None

    def cypher(self, query):
        from neo4j import GraphDatabase
        with GraphDatabase.driver(self.env["uri"], auth=(self.env["user"], self.env["pw"])) as d, d.session() as s:
            return [r.data() for r in s.run(query, w=self.world)]

    def generations(self):
        rows = self.cypher("MATCH (n:Entity {world_id:$w}) RETURN DISTINCT n.graph_generation AS g")
        active = self.cypher("MATCH (m:SherpaMeta {world_id:$w}) RETURN m.active_generation AS g")
        return [r["g"] for r in rows], active[0]["g"]

    def assert_settled(self):
        written, active = self.generations()
        assert written == [active]
        assert self.rows() == []
        assert store.unfinished_state(self.world) is None
        assert self.graph_usable()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    world = "outage_" + uuid.uuid4().hex[:8]
    root = (tmp_path / "src").resolve()
    (root / "sys").mkdir(parents=True)
    (root / "sys" / "MAIN1.cbl").write_text(_PROGRAM.format("MAIN1", "CALL 'SUB1'."))
    (root / "sys" / "SUB1.cbl").write_text(_PROGRAM.format("SUB1", "GOBACK."))
    (root / "sys" / "memo.txt").write_text("firstword MAIN1\n")
    register_test_world(world)
    env = world_neo4j._env()
    proxy = FaultProxy(env["uri"])
    monkeypatch.setenv("NEO4J_URI", proxy.uri)
    monkeypatch.setattr(ops_search_checks, "verify_graph_only", lambda *a: {"status": "ok", "stages": []})
    try:
        worlds.register(world, str(root))
        ready = Folder(world, root, proxy, env)
        assert ready.refresh()["last_run_status"] == "auto_published"   # 公開先の記録ができる
        yield ready
    finally:
        monkeypatch.setenv("NEO4J_URI", env["uri"])
        proxy.close()
        worlds.delete(world)
        with db._connect() as c:
            c.execute("DELETE FROM search_publications WHERE world=%s", (world,))
        store.delete_world_row(world)


def _break(folder, fault):
    """`down`＝つながらない／`write`＝新しい世代の書き込みの途中／`switch`＝世代の切り替えの途中／`tidy`＝切り替えた後の後片付けで切れる。"""
    if fault == "down":
        folder.proxy.fired.set()
    else:
        marker, skip = {"write": ("UNWIND $rows", 0), "switch": ("MERGE (m:SherpaMeta", 0),
                        "tidy": ("DETACH DELETE", 1)}[fault]
        folder.proxy.arm(marker, skip=skip)


@pytest.mark.parametrize("recover", ["refresh", "rebuild"])
@pytest.mark.parametrize("fault", ["down", "write"])
def test_failed_graph_repair_leaves_nothing_unfinished(folder, fault, recover):
    """変更の無い「更新」でグラフを直せなくても、何も入れ替えていなければ「途中で止まった」とせず、直った後はどちらの操作でも戻る。"""
    folder.cypher("MATCH (m:SherpaMeta {world_id:$w}) SET m.node_count=m.node_count+5")
    _break(folder, fault)

    shown = folder.refresh()
    assert shown["last_run_status"] == "failed"
    assert shown["last_failure_message"] == "前回の取り込みは失敗しました（資料どうしの関係を作り直せませんでした）"
    assert folder.rows() == []
    assert folder.hits("firstword") == 1

    folder.proxy.restore()
    if recover == "refresh":
        assert folder.refresh()["last_run_status"] == "auto_published"
    else:
        assert folder.rebuild()["status"] == "completed"
    folder.assert_settled()


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("fault", ["switch", "tidy"])
def test_graph_rebuild_resumes_its_own_interrupted_swap(folder, fault, changed):
    """「グラフのみ再構築」が切り替えの途中や後片付けで止まっても、もう一度押せば作り直せる。"""
    if changed:
        (folder.root / "sys" / "memo.txt").write_text("secondword MAIN1\n")
    _break(folder, fault)
    assert folder.rebuild()["status"] == "failed"
    assert folder.proxy.fired.is_set()
    assert folder.hits("firstword") == 1
    assert folder.rebuild()["status"] == "failed"
    assert folder.rows() == [{"graph": "swapped"}]
    if changed:
        assert not folder.graph_usable()

    folder.proxy.restore()
    assert folder.rebuild()["status"] == "completed"
    folder.assert_settled()
    assert folder.refresh()["last_run_status"] == "auto_published"
    folder.assert_settled()


@pytest.mark.parametrize("fault", ["down", "write"])
def test_graph_rebuild_failure_before_swap_keeps_current_graph(folder, fault):
    """グラフを切り替える前に再構築が失敗したら、それまで使えていたグラフを使えないままにしない。"""
    (folder.root / "sys" / "memo.txt").write_text("secondword MAIN1\n")
    before = folder.generations()[1]
    assert folder.graph_usable()
    _break(folder, fault)

    assert folder.rebuild()["status"] == "failed"
    assert folder.rows() == []
    assert folder.generations()[1] == before
    assert folder.graph_usable()

    folder.proxy.restore()
    assert folder.rebuild()["status"] == "completed"
    folder.assert_settled()


@pytest.mark.parametrize("other", ["ledger", "es"])
def test_graph_rebuild_preserves_other_pending_work(folder, other):
    """台帳と一緒に切り替える途中や、他の項目を持つ行は再構築で上書きしない。"""
    world = folder.world
    targets = ("graph",) if other == "ledger" else ("graph", "es")
    with replace_rows.begin_rewrite(world, {}, targets=targets) as row:
        if other == "ledger":
            store.stage_ledger(world, [], [], row=row)
        replace_rows.before_swap(row, world, "graph", old=["previous"])
        before = replace_rows.read_row(row.id)
    assert folder.rebuild()["status"] == "failed"
    after = replace_rows.read_row(row.id)
    assert after.ingest_no == before.ingest_no
    assert after.items == before.items
    assert after.old_things == before.old_things


def test_locked_graph_does_not_hold_the_worker(folder, monkeypatch):
    """ほかの接続がグラフをつかんだままでも、書き込みの上限で失敗として終わり、離れた後の「更新」で反映する。"""
    from neo4j import GraphDatabase

    monkeypatch.setattr(world_neo4j.neo4j_deadline, "WRITE_TIMEOUT_S", 2.0)
    (folder.root / "sys" / "memo.txt").write_text("secondword MAIN1\n")
    with GraphDatabase.driver(folder.env["uri"], auth=(folder.env["user"], folder.env["pw"])) as d, d.session() as s:
        tx = s.begin_transaction()
        tx.run("MATCH (m:SherpaMeta {world_id:$w}) SET m.held=1", w=folder.world).consume()
        release = threading.Timer(40, tx.rollback)
        release.start()
        try:
            started = time.monotonic()
            shown = folder.refresh()
            waited = time.monotonic() - started
        finally:
            release.cancel()
            release.join()
            if not tx.closed():
                tx.rollback()
    assert waited < 30
    assert shown["last_run_status"] == "failed"
    assert folder.hits("firstword") == 1

    assert folder.refresh()["last_run_status"] == "auto_published"
    assert folder.hits("secondword") == 1
    folder.assert_settled()
