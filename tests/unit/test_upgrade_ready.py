"""移行の道具の `ready`（M5）: 偽の ES と Docker の応答で、次へ進んでよくない状態のそれぞれで不合格になり、全部そろえば合格。"""
from __future__ import annotations

import copy
import os

import pytest

from scripts.upgrade_parts import cli, common, ready, sizes

ALIAS = "sherpa-kb-folder-0123456789"
NEW = ALIAS + "-g200"
OLD = ALIAS + "-g100"
SAVED = {"started_at": "2026-12-18T00:00:00Z", "restarts": 0}


def _es(**over):
    data = {
        "/_alias/sherpa-kb-*": {NEW: {"aliases": {ALIAS: {}}}},
        ready.INDICES: [{"index": NEW}],
        f"/{NEW}/_mapping": {NEW: {"mappings": {"_meta": {"doc_count": 10, "mapping_version": "15"}}}},
        f"/{NEW}/_count": {"count": 10},
    }
    data.update(over)
    return lambda path: copy.deepcopy(data.get(path))


def _run(saved=SAVED, container=None, es=None):
    rep = common.Report()
    ready.check(rep, saved, container if container is not None else dict(SAVED), es or _es(), "15")
    return rep


def test_all_good_passes():
    rep = _run()
    assert not rep.failed()
    assert ALIAS not in rep.render() and "folder" not in rep.render()


@pytest.mark.parametrize("kw", [
    {"saved": None},                                                    # --start を流していない
    {"container": {"started_at": "2026-12-18T01:00:00Z", "restarts": 0}},  # 起動時刻が変わった
    {"container": {"started_at": SAVED["started_at"], "restarts": 1}},     # 起動し直しの回数が増えた
    {"es": _es(**{ready.INDICES: [{"index": NEW}, {"index": OLD}]})},
    {"es": _es(**{"/_alias/sherpa-kb-*": {OLD: {"aliases": {ALIAS: {}}}},
                  ready.INDICES: [{"index": NEW}, {"index": OLD}]})},
    {"es": _es(**{"/_alias/sherpa-kb-*": {}})},                           # 別名が付いていない
    {"es": _es(**{f"/{NEW}/_count": {"count": 9}})},                      # 件数が違う
    {"es": _es(**{f"/{NEW}/_mapping": {NEW: {"mappings": {"_meta": {"doc_count": 10, "mapping_version": "14"}}}}})},
    {"es": lambda path: None},                                          # ES につながらない
])
def test_each_problem_fails(kw):
    assert _run(**kw).failed()


def test_start_then_check_via_cli(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env = tmp_path / "e.env"
    env.write_text("COMPOSE_PROJECT_NAME=box-a\n", encoding="utf-8")
    state = tmp_path / "ready.json"
    box = {"started_at": SAVED["started_at"], "restarts": 0, "memory": 0, "oom": False}
    monkeypatch.setattr(sizes, "es_container", lambda project: dict(box))
    fake = _es()
    monkeypatch.setattr(sizes, "es_get", lambda url, path, *a, **k: fake(path))
    monkeypatch.setattr(ready, "mapping_version", lambda: "15")
    base = ["--root", str(tmp_path), "--env", str(env), "ready", "--state", str(state)]
    assert cli.main(base) == common.EXIT_NG  # 控えが無い
    assert cli.main([*base, "--start"]) == common.EXIT_OK
    assert oct(state.stat().st_mode & 0o777) == "0o600"
    assert cli.main(base) == common.EXIT_OK
    box["restarts"] = 1
    assert cli.main(base) == common.EXIT_NG


def test_start_without_container_is_usage_error(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env = tmp_path / "e.env"
    env.write_text("COMPOSE_PROJECT_NAME=box-a\n", encoding="utf-8")
    monkeypatch.setattr(sizes, "es_container", lambda project: None)
    argv = ["--root", str(tmp_path), "--env", str(env), "ready", "--start", "--state", str(tmp_path / "s.json")]
    assert cli.main(argv) == common.EXIT_USAGE
    assert not (tmp_path / "s.json").exists()


def test_world_option_judges_only_that_folder(monkeypatch):
    other = "sherpa-kb-other-9999999999"
    monkeypatch.setattr(ready, "alias_of", lambda w: ALIAS if w == "folder" else "sherpa-kb-missing")
    es = _es(**{ready.INDICES: [{"index": NEW, "docs.count": "10", "pri.store.size": "2048"},
                                {"index": other + "-g1"}, {"index": other + "-g2"}],
                "/_alias/sherpa-kb-*": {NEW: {"aliases": {ALIAS: {}}}, other + "-g2": {"aliases": {other: {}}}}})
    rep = _run(es=es)
    assert rep.failed()  # 全部を見ると、もう 1 つの資料フォルダの索引が 2 本
    rep = common.Report()
    ready.check(rep, SAVED, dict(SAVED), es, "15", world="folder")
    assert not rep.failed()
    assert "資料フォルダ folder" in rep.render() and "2.0KB" in rep.render()
    rep = common.Report()
    ready.check(rep, SAVED, dict(SAVED), es, "15", world="nothing")
    assert rep.failed()
