"""管理画面の資料名検索と関係表示。"""
import pathlib
import subprocess

from sherpa.preview_service import _preview_entities_relations


def test_filename_pattern_matches_only_basename():
    worker = pathlib.Path(__file__).resolve().parents[2] / "web/ingest-filename-worker.js"
    check = r"""
const names = ['a.xlsx/foo.txt', 'folder/abc.XLSX'];
const assert = require('node:assert/strict');
assert.deepEqual(findNames(names, '*.xlsx', false), [1]);
assert.deepEqual(findNames(names, '^abc[.]xlsx$', true), [1]);
assert.throws(() => findNames(names, '[', true));
"""
    subprocess.run(["node", "-e", "const self = {};\n" + worker.read_text() + check], timeout=5, check=True)


def test_relation_keeps_both_file_paths_for_duplicate_names():
    nodes = [{"cid": x, "name": "same", "path": x, "label": "Module"} for x in ["P/a", "P/b"]]
    _, edges = _preview_entities_relations(nodes, [{"src": "P/a", "dst": "P/b", "type": "INVOKES"}])
    assert (edges[0]["src_path"], edges[0]["dst_path"]) == ("P/a", "P/b")


def test_period_parent_corrections_reject_cycles_and_keep_projects_separate():
    import pytest

    from sherpa.ingest import folder_corrections, periods

    found = periods.read_periods([f"{p}/{i}期/a.md" for p in ("P", "Q") for i in range(1, 4)], lambda _: None)
    folder_corrections.apply_parents(found, {"P": {"3期": "1期"}})
    assert found.by_pj["P"].parents[-1].parent == "1期"
    assert found.by_pj["Q"].parents[-1].parent == "2期"
    with pytest.raises(ValueError):
        folder_corrections.apply_parents(found, {"P": {"1期": "3期"}})


def test_relation_exclusion_is_directional_and_changes_signature():
    from sherpa.ingest import folder_corrections, resolve_settings

    edge = {"src": "a", "dst": "b", "type": "INVOKES"}
    other = {**edge, "src": "b", "dst": "a"}
    key = folder_corrections.edge_key(edge)
    settings = {"corrections": {"edges": {key: ["P/a", "P/b", "INVOKES"]}}}
    assert resolve_settings.signature_material(settings)
    assert folder_corrections.keep_edges([edge, other], settings) == [other]
    assert folder_corrections.keep_edges([edge, other], {}) == [edge, other]


def test_nested_project_and_period_corrections_isolate_graph_and_comparison():
    import pytest

    from sherpa import period_compare
    from sherpa.ingest import folder_corrections
    from sherpa.ingest.graph import PeriodSelect
    from sherpa.schemas_resolve import FolderCorrection

    rels = [f"{p}/{i}期/a.md" for p in ("P/X", "P/X/Y", "P/Z") for i in range(1, 4)]

    changes = {}
    edits = [{"boundary": "P/X"}, {"boundary": "P/X/Y"}, {"period_path": "P/X/2期", "skip": True},
             {"period_path": "P/X/Y/3期", "parent": "1期"}]
    for edit in edits:
        folder_corrections.update(changes, FolderCorrection(revision="", **edit), rels, lambda _: None)
    ps = PeriodSelect(folder_corrections.recognize(rels, lambda _: None, changes))
    assert ps.period_of("P/X/2期/a.md") is None
    assert ps.narrow(["P/X/1期/a.md", "P/Z/3期/a.md"], "P/X/Y/3期/a.md")[0] == []
    for path, parent in (("P/X", "1期"), ("P/X/Y", "1期"), ("P/Z", "2期")):
        cp = period_compare.counterpart(ps, rels, f"{path}/3期/a.md")
        assert cp.before.rel == f"{path}/{parent}/a.md"
    with pytest.raises(ValueError):
        folder_corrections.recognize(rels, lambda _: None, {**changes, "sources": {"P/X/3期": "2期"}})
    for edit in reversed(edits):
        folder_corrections.update(changes, FolderCorrection(revision="", auto=True, **edit), rels, lambda _: None)
    assert changes == {}


def test_skipped_period_does_not_change_another_place_in_same_project():
    from sherpa import period_compare
    from sherpa.ingest import folder_corrections
    from sherpa.ingest.graph import PeriodSelect

    rels = [f"P/{place}/{i}期/a.md" for place in ("X", "Y") for i in range(1, 4)]
    ps = PeriodSelect(folder_corrections.recognize(rels, lambda _: None, {"skip": ["P/X/2期"]}))
    for place, parent in (("X", "1期"), ("Y", "2期")):
        cp = period_compare.counterpart(ps, rels, f"P/{place}/3期/a.md")
        assert cp.before and cp.before.rel == f"P/{place}/{parent}/a.md"
