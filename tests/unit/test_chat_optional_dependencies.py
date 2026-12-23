"""任意の検索・作成機能の停止と復旧。"""
import threading
from types import SimpleNamespace

import pytest

from sherpa import agentic_search, chat_run, marp_render, runtime_deps, scope_sel
from sherpa.providers.codex import diagram_bridge, turn_files
from sherpa.routers import chat


def test_shared_turn_uses_graph_only_for_hints_unless_required(monkeypatch):
    from neo4j.exceptions import ConfigurationError

    sessions = []
    monkeypatch.setattr(runtime_deps, "_neo4j_driver_config", lambda: ("invalid://fake", "u", "p"))
    monkeypatch.setattr(chat_run, "stream_message", lambda session, *a, **kw: sessions.append(session) or [])
    for tools in ({"graph": False}, {}):
        chat_run._turn_run_fn("q", "w", "u", scope_sel.ALL, False, tools=tools)(1)(threading.Event(), lambda _: None)
    assert sessions[0] is None and sessions[1] is not None
    with chat_run._chat_session(scope_sel.ALL, {}, {}) as hints:
        with pytest.raises(ConfigurationError):
            hints.run("RETURN 1")
    with pytest.raises(ConfigurationError):
        with chat_run._chat_session(scope_sel.ALL, {"graph": True}, {}):
            pytest.fail("必須のグラフの設定エラーを無視した")
    monkeypatch.setattr(runtime_deps, "_driver", lambda: SimpleNamespace(
        session=lambda: FakeSession(), verify_connectivity=lambda: None))
    with chat_run._chat_session(scope_sel.ALL, {}, {}) as hints:
        assert hints.run("RETURN 1") == [1]


class FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def run(self, query):
        return [1]


def test_grep_only_skips_probes_and_off_is_not_cached(monkeypatch):
    a = agentic_search
    calls = []
    monkeypatch.setattr(a, "_tools_availability_cache", {})
    monkeypatch.setattr(a.base, "available", lambda: calls.append("es") or True)
    monkeypatch.setattr(a, "_graph_available", lambda: calls.append("graph") or False)
    monkeypatch.setattr(chat.store, "get_settings", lambda uid: {})
    monkeypatch.setattr(chat.store, "_read_system_settings_fresh", lambda: {})
    monkeypatch.setattr(chat, "get_provider", lambda *a, **k: SimpleNamespace(_agentic_target_check=lambda: None))
    off = {"grep": True, "graph": False, "fulltext": False}
    assert chat._prepare_agentic_snapshot("u", False, tools=off)[-1] == off
    assert calls == []
    graph = {"graph": True, "fulltext": False}
    with pytest.raises(chat.HTTPException) as error:
        chat._validate_tools_availability(graph, a.tool_availability(tools=graph))
    assert error.value.status_code == 422 and calls == ["graph"]
    monkeypatch.setattr(a, "_graph_available", lambda: True)
    assert a.tool_availability(force=True, tools=graph)["graph"]
    assert a.tool_availability()["fulltext"] and calls == ["graph", "es"]


def test_bridge_start_failure_only_disables_diagrams(tmp_path, monkeypatch):
    env = SimpleNamespace(enabled=True, bins={"mmdc": True}, node=True, chrome=True)
    monkeypatch.setattr(diagram_bridge.sandbox, "tool_environment", lambda: env)
    blocked = tmp_path / "first"
    blocked.write_text("file")
    with diagram_bridge.serve(blocked, {}) as errors:
        assert errors[0].stage == "setup"
    with diagram_bridge.serve(tmp_path, {}) as errors:
        assert not errors
        assert (tmp_path / "mermaid").is_dir()


def test_failed_authoring_does_not_convert(tmp_path):
    (tmp_path / "deck.md").write_text("---\nmarp: true\n---\n")
    st = SimpleNamespace(run_dir=tmp_path, answer="", _marp_failed=False)
    files = []
    turn_files._collect_new_files(st, {"lens": "author"}, tmp_path, set(), files,
                                  pytest.fail, pytest.fail, SimpleNamespace(stop_event=threading.Event()))
    assert len(files) == 1 and not st._marp_failed


def test_cancel_between_formats_and_retry(tmp_path, monkeypatch):
    md = tmp_path / "deck.md"
    md.write_text("---\nmarp: true\n---\n# title\n")
    stop = threading.Event()
    calls = []

    def render(*args, **kw):
        calls.append(1)
        if len(calls) == 1:
            stop.set()
        return False

    monkeypatch.setattr(marp_render, "_run_render", render)
    monkeypatch.setattr(marp_render, "_unshare_available", lambda: True)
    for expected in (1, 4):
        stop.clear()
        marp_render.render_outputs([md], marp_bin=str(md), chrome_path="fake", theme_dirs=[],
                                   containment_root=tmp_path, stop=stop)
        assert len(calls) == expected


def test_tool_availability_records_at_after_probe_completes(monkeypatch):
    """鮮度の起点 at はプローブ完了後に記録する（開始前だと TTL ≦ プローブ所要の構成で single-flight が崩れる）。"""
    import time
    from sherpa.es import base as es_base
    a = agentic_search
    monkeypatch.setattr(a, "_tools_availability_cache", {})

    def _slow_es():
        time.sleep(0.05)
        return True

    monkeypatch.setattr(es_base, "available", _slow_es)
    monkeypatch.setattr(a, "_graph_available", lambda: True)
    before = time.monotonic()
    a.tool_availability()
    assert a._tools_availability_cache["fulltext"][0] - before >= 0.04
