"""全体の取り込み（`runs.full_run`）を外部サービス無しで動かす試験の差し替えの土台。本番のコードからは使わない。

全体の取り込みは、グラフを `world_neo4j.write_world` で書いて窓で `switch_world` で切り替え、ES は `es.build.build_index`
（部分更新の外の道）で作って窓で付け替える。`load_world`・`index_world` の形の偽物 1 つで、両方の道を差し替える。
"""
from __future__ import annotations


def stub_graph_load(monkeypatch, load) -> None:
    """`load_world` の形の偽物 `load` で、グラフの読み込み（`load_world`）と書き込み・切り替え（`write_world`・`switch_world`）を差し替える。
    `load` は書き込みのときに呼ぶ（失敗は窓の前の失敗になる）。切り替えは `load` の戻り値を返すだけ。
    """
    from sherpa.ingest import world_neo4j
    from sherpa.ingest.world_neo4j_write import GraphDraft

    def write(nodes, edges, world, uri, user, pw, plugin_failures=None, unparsed_sources=None, build_report=None):
        kw = {"build_report": build_report} if build_report else {}
        loaded = load(nodes, edges, world, uri, user, pw, plugin_failures=plugin_failures,
                      unparsed_sources=unparsed_sources, row=None, **kw)
        return GraphDraft(world, "stub", None, 0, 0, loaded)

    monkeypatch.setattr(world_neo4j, "load_world", load)
    monkeypatch.setattr(world_neo4j, "write_world", write)
    monkeypatch.setattr(world_neo4j, "switch_world", lambda draft, uri, user, pw, *, row, tidy=True: draft.loaded)
    monkeypatch.setattr(world_neo4j, "drop_old_generations", lambda world, uri, user, pw, *, row: None)


def stub_es_index(monkeypatch, index) -> None:
    """`index_world` の形の偽物 `index` で、ES の作り直し（`index_world`）と窓の前の作り直し（`build_index`）を差し替える。
    `build_index` は `index` の結果をそのまま返し、付け替えを待つ索引は作らない。
    """
    from sherpa.es import base, build

    # 部分更新の事前確認でも実際の ES には接続しない。
    from sherpa.store import es_marks
    monkeypatch.setattr(base, "_http", lambda *a, **kw: {"count": 0})
    monkeypatch.setattr(es_marks, "read", lambda world, **kw: None)

    monkeypatch.setattr(build, "index_world", index)
    monkeypatch.setattr(build, "build_index",
                        lambda world, settings=None, content_sig=None, progress=None, *, row:
                        (index(world, content_sig=content_sig, progress=progress, row=row), None))


def sync_offline(world, **kwargs):
    """架空の署名を公開台帳に記録せず、同期本体の分岐を確かめる。"""
    from sherpa.ingest.runs import change_sync

    mark = change_sync.stage_progress._stage_writer_mark()
    try:
        return change_sync._sync_impl(world, **kwargs)
    finally:
        change_sync.substage.unbind()
        change_sync.stage_progress._close_stage_writers(mark)
