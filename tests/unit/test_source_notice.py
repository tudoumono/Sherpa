"""ソースの所在、読み取り、回答根拠への採用を混同しない。"""
from types import SimpleNamespace

import pytest

from sherpa import scope_sel, tool_call_log
from sherpa.providers import base
from sherpa.providers.codex.source_notice import evidence_notice


@pytest.mark.parametrize("tool,status,expected", [
    ("read_doc", "ok", "開いた記録はあります"),
    ("read_around", "error", "読み取りに失敗"),
    ("ripgrep_search", "ok", "検索でソースが見つかりました"),
    ("list_docs", "ok", "候補があります"),
])
def test_read_evidence(tool, status, expected):
    log = tool_call_log.MergedCallLog()
    log.rows.append({"tool": tool, "status": status, "docs": [{"doc": "app/demo.py"}]})
    st = SimpleNamespace(_scope_source_state="present", _layer="both", call_log=log, _mcp_read_docs=[])
    note = evidence_notice(st, scope_sel.ALL)
    assert expected in note and "demo" not in note
    assert "候補があります" in evidence_notice(st, ["other"])
    st._scope_source_state = "unknown"
    assert "あるか確認できません" in evidence_notice(st, ["other"])
    st._layer = "docs"
    assert not evidence_notice(st, scope_sel.ALL)


def test_unreadable_subtree_is_unknown_and_recovery_is_visible(monkeypatch):
    from sherpa import doc_ledger, documents

    monkeypatch.setattr(base, "_scope_kinds_cache", {})
    monkeypatch.setattr(doc_ledger, "ledger_rels", lambda w: ["manual.md"])

    def partial(*a, skipped, **kw):
        skipped["unreadable_dir"] = 1
        return {"manual.md"}

    monkeypatch.setattr(documents, "scope_rel_set", partial)
    assert base._scope_evidence_kinds("demo", scope_sel.ALL, None) is None
    monkeypatch.setattr(documents, "scope_rel_set", lambda *a, **kw: {"manual.md", "module.py"})
    assert "source" in base._scope_evidence_kinds("demo", scope_sel.ALL, None)[0]


def test_read_overrides_stale_absence_but_does_not_confirm_claim(monkeypatch):
    from sherpa.providers.codex import structured
    from sherpa.providers.codex.source_notice import source_observed

    st = SimpleNamespace(_scope_source_state="absent", _layer="both", call_log=None,
                         _mcp_read_docs=["app/demo.py"])
    monkeypatch.setattr(structured, "_scope_evidence_kinds", lambda *a: ({"spec_doc"}, set()))
    claims, meta, _, unavailable = structured._apply_codex_evidence_gate(
        [{"status": "confirmed", "evidence_kinds": ["spec_doc"]}], lens="spec",
        world="demo", scope_paths=scope_sel.ALL, layer="both", personal_read=False,
        source_observed_in_scope=source_observed(st, scope_sel.ALL))
    assert "source" not in unavailable and meta["demoted"] == 1
    assert claims[0]["status"] == "inferred"
    assert "開いた記録はあります" in evidence_notice(st, scope_sel.ALL)
    assert not source_observed(st, ["elsewhere"])


def test_no_negative_cache_when_source_added(monkeypatch):
    from sherpa import doc_ledger, documents

    monkeypatch.setattr(base, "_scope_kinds_cache", {})
    monkeypatch.setattr(doc_ledger, "ledger_rels", lambda w: ["a/manual.md"])
    files = {"a/manual.md"}

    def scan(world, paths, **kw):
        assert paths == ["a"]
        return files

    monkeypatch.setattr(documents, "scope_rel_set", scan)
    assert "source" not in base._scope_evidence_kinds("demo", ["a"], None)[0]
    files.add("a/new.ts")
    assert "source" in base._scope_evidence_kinds("demo", ["a"], None)[0]


def test_search_hit_overrides_absence_without_claiming_read():
    from sherpa.providers.codex.source_notice import source_observed

    log = tool_call_log.MergedCallLog()
    row = {"tool": "ripgrep_search", "status": "ok", "docs": [{"doc": "app/example.py"}]}
    log.rows.append(row)
    st = SimpleNamespace(_scope_source_state="absent", _layer="both", call_log=log, _mcp_read_docs=[])
    assert source_observed(st, ["app"])
    assert not source_observed(st, ["other"])
    assert "開いた記録は確認できません" in evidence_notice(st, ["app"])
    row["status"] = "error"
    assert not source_observed(st, ["app"])
