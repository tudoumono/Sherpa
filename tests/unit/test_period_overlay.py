"""期の重ね合わせの対応表（`ingest.graph.overlay`）: 時点で有効な原本・置き換わった版・未来の版・ノードの印。"""
from __future__ import annotations

from pathlib import Path

from sherpa.ingest import periods
from sherpa.ingest.graph import build as gbuild
from sherpa.ingest.graph import overlay
from sherpa.ingest.graph.periods_select import PeriodSelect
from sherpa.ingest.graph.select import resolve_nearest

ROOT = Path(__file__).resolve().parents[2]
OV = ROOT / "fixtures" / "period-overlay"
PP = ROOT / "fixtures" / "corpus" / "period-proj"
K = "販売管理/基幹/"
J = "販売管理/バッチ/"


def _rels(root: Path) -> list:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def _ps(root: Path, rels=None) -> PeriodSelect:
    rels = _rels(root) if rels is None else rels

    def read_text(rel):
        p = root / rel
        return p.read_text(encoding="utf-8") if p.is_file() else None
    return PeriodSelect(periods.read_periods(rels, read_text))


def _map(root: Path, at=None):
    ps = _ps(root)
    return ps, overlay.effective_map(ps, _rels(root), at)


def test_latest_picks_newest_version_per_logical_path():
    _ps_, m = _map(OV)
    got = {k: (e.rel, e.basis) for k, e in m.files.items()}
    assert got[K + "src/PGMA.cbl"] == (K + "2026年度/src/PGMA.cbl", overlay.PLACED)
    assert got[K + "src/PGMB.cbl"] == (K + "2025年度/src/PGMB.cbl", overlay.INHERITED)
    assert got[K + "src/PGMC.cbl"] == (K + "2026年度/src/PGMC.cbl", overlay.PLACED)
    assert got[K + "src/PGMD.cbl"] == (K + "2025年度/src/PGMD.cbl", overlay.INHERITED)
    assert got[K + "src/PGME.cbl"] == (K + "2024年度/src/PGME.cbl", overlay.INHERITED)
    assert got[K + "copy/CPYX.cpy"] == (K + "2024年度/copy/CPYX.cpy", overlay.INHERITED)
    assert got[J + "jcl/JOBC.jcl"] == (J + "2025年度/jcl/JOBC.jcl", overlay.PLACED)
    assert m.superseded == {K + "2024年度/src/PGMA.cbl", K + "2024年度/src/PGMB.cbl", K + "2024年度/src/PGMC.cbl",
                            K + "2024年度/jcl/JOBD.jcl", "販売管理/共通部品/v1.0/copy/CPYV.cpy"}
    assert m.future == frozenset()
    assert not any("変更一覧" in k for k in m.files)
    assert all(not k.startswith("会計/") and "共通/copy" not in k for k in m.files)   # 期の外は入れない


def test_past_time_excludes_later_versions():
    ps = _ps(OV)
    at = {K.rstrip("/"): "2025年度"}
    m = overlay.effective_map(ps, _rels(OV), at)
    assert m.files[K + "src/PGMA.cbl"].rel == K + "2024年度/src/PGMA.cbl"
    assert m.files[K + "src/PGMB.cbl"].basis == overlay.PLACED
    assert all("2026年度" not in e.rel for e in m.files.values())
    assert m.future == {K + "2026年度/src/PGMA.cbl", K + "2026年度/src/PGMC.cbl", K + "2026年度/jcl/JOBD.jcl",
                        K + "2026年度/jcl/JOBV.jcl"}
    assert K + "2024年度/src/PGMB.cbl" in m.superseded


def test_chain_kind_reflects_change_list_or_name_order():
    _ps_, m = _map(OV)
    assert m.files[K + "src/PGMA.cbl"].chain == overlay.SAME
    assert m.files[K + "src/PGMB.cbl"].chain == overlay.LIST       # 2026年度の変更一覧の基準が 2025年度
    assert m.files[K + "src/PGME.cbl"].chain == overlay.LIST       # 2025年度の基準が 2024年度


def test_variance_folders_are_one_program_and_unordered_names_use_change_lists():
    _ps_, m = _map(PP)
    fee = m.files["注文管理/改修/src/app/Fee.java"]
    assert (fee.rel, fee.variance) == ("注文管理/改修/2期/ソース/app/Fee.java", True)
    assert "注文管理/改修/1期/src/app/Fee.java" in m.superseded
    assert m.files["帳票/改修/app/Print.java"].rel == "帳票/改修/改良版/app/Print.java"
    assert m.undecided == ()


def test_name_order_without_change_list_marks_chain_as_order():
    rels = ["sys/本体/1次/a.cbl", "sys/本体/2次/a.cbl", "sys/本体/3次/b.cbl", "sys/x.cbl"]
    ps = PeriodSelect(periods.read_periods(rels, lambda _r: None))
    m = overlay.effective_map(ps, rels)
    a = m.files["sys/本体/a.cbl"]
    assert (a.rel, a.basis, a.chain) == ("sys/本体/2次/a.cbl", overlay.INHERITED, overlay.ORDER)
    assert m.superseded == {"sys/本体/1次/a.cbl"}
    assert "sys/x.cbl" not in m.files


def test_places_comparable_only_when_period_names_overlap():
    ps = _ps(OV)
    assert overlay.places_comparable(ps, K.rstrip("/"), J.rstrip("/"))
    assert not overlay.places_comparable(ps, K.rstrip("/"), "販売管理/共通部品")
    assert overlay.places_comparable(ps, None, "販売管理/共通部品")


def test_graph_nodes_carry_latest_marks_only_inside_periods():
    files = sorted((p, p.relative_to(OV).as_posix()) for p in OV.rglob("*") if p.is_file())
    nodes, _edges, _flags = gbuild.build_world(str(OV), "w", files=files)
    by = {(n["path"], n["name"]): n for n in nodes}
    assert by[(K + "2026年度/src/PGMA.cbl", "PGMA")]["latest"] is True
    assert by[(K + "2026年度/src/PGMA.cbl", "PGMA")]["latest_basis"] == overlay.PLACED
    assert by[(K + "2024年度/src/PGMA.cbl", "PGMA")]["latest"] is False
    assert "latest_basis" not in by[(K + "2024年度/src/PGMA.cbl", "PGMA")]
    assert by[(K + "2025年度/src/PGMB.cbl", "PGMB")]["latest_basis"] == overlay.INHERITED
    assert "latest" not in by[("会計/src/PGMA.cbl", "PGMA")]
    assert "latest" not in by[("販売管理/共通/copy/CPYZ.cpy", "CPYZ")]


def _clist(period, basis):
    return f"{period} の変更一覧（基準: {basis}）\n"


def _found(files: dict) -> PeriodSelect:
    return PeriodSelect(periods.read_periods(sorted(files), lambda r: files.get(r)))


def test_variance_is_limited_to_the_folders_below_the_period_of_one_place():
    files = {"docs/1期/A.md": "x", "docs/2期/A.md": "x",
             "設計/1期/docs/X.md": "x", "設計/2期/設計/X.md": "x", "設計/1期/A.md": "x", "設計/2期/A.md": "x"}
    ps = _found(files)
    m = overlay.effective_map(ps, sorted(files))
    assert m.logical["設計/1期/A.md"] == "設計/A.md"            # トップフォルダ名はそろえない
    assert m.logical["設計/2期/設計/X.md"] == m.logical["設計/1期/docs/X.md"] == "設計/docs/X.md"
    assert m.logical["docs/2期/A.md"] == "docs/A.md"
    assert {e.rel for e in m.files.values()} == {"docs/2期/A.md", "設計/2期/A.md", "設計/2期/設計/X.md"}


def test_three_way_variance_is_one_program_and_deterministic():
    files = {"P/1期/src/A.java": "x", "P/2期/ソース/A.java": "x", "P/3期/source/A.java": "x",
             **{f"P/{n}/README.md": "x" for n in ("1期", "2期", "3期")}}
    keys = {overlay.effective_map(_found(files), sorted(files)).logical[r] for r in files if r.endswith(".java")}
    assert len(keys) == 1
    m = overlay.effective_map(_found(files), sorted(files))
    assert m.files[next(iter(keys))].rel == "P/3期/source/A.java"
    assert {"P/1期/src/A.java", "P/2期/ソース/A.java"} <= m.superseded


def test_two_originals_of_one_period_on_one_logical_path_are_left_undecided():
    files = {"P/1期/src/A.java": "x", "P/2期/ソース/A.java": "x", "P/2期/src/A.java": "x", "P/2期/src/B.java": "x",
             "P/1期/src/B.java": "x", "P/1期/ソース/C.java": "x", "P/2期/src/C.java": "x"}
    m = overlay.effective_map(_found(files), sorted(files))
    collided = {m.logical[r] for r in ("P/2期/ソース/A.java", "P/2期/src/A.java")}
    assert len(collided) == 1 and collided <= set(m.undecided)
    assert "P/2期/ソース/A.java" not in m.superseded and "P/2期/src/A.java" not in m.superseded


def test_a_period_skipped_by_the_change_list_is_past_not_future():
    files = {"P/1期/src/A.cbl": "x", "P/2期/src/A.cbl": "x", "P/3期/src/A.cbl": "x", "P/2期/src/B.cbl": "x",
             "P/3期/変更一覧.csv": _clist("3期", "1期")}
    m = overlay.effective_map(_found(files), sorted(files))
    assert m.files["P/src/A.cbl"].rel == "P/3期/src/A.cbl"
    assert {"P/1期/src/A.cbl", "P/2期/src/A.cbl"} <= m.superseded
    assert m.future == frozenset()
    assert "P/src/B.cbl" in m.undecided            # 3期は 1期を基準にした＝2期の追加が 3期にあるかは決めない


def test_past_time_on_unordered_names_puts_later_versions_in_future():
    ps = _ps(PP)
    m = overlay.effective_map(ps, _rels(PP), {"帳票/改修": "初版"})
    assert m.files["帳票/改修/app/Print.java"].rel == "帳票/改修/初版/app/Print.java"
    assert {"帳票/改修/改良版/app/Print.java", "帳票/改修/改良版/app/Fmt.java"} <= m.future
    assert "帳票/改修/app/Fmt.java" not in m.files and "帳票/改修/app/Fmt.java" not in m.undecided


def test_last_period_follows_ancestors_across_places():
    files = {"P/本体/初版/a.md": "x", "P/本体/改訂版/a.md": "x", "P/本体/最終版/a.md": "x",
             "P/本体/改訂版/変更一覧.csv": _clist("改訂版", "初版"), "P/本体/最終版/変更一覧.csv": _clist("最終版", "改訂版"),
             "P/別/初版/b.md": "x", "P/別/最終版/b.md": "x"}
    ps = _found(files)
    slots = overlay.outer_places(ps.found)
    assert overlay.last_period(ps.found, slots["P/別"]) == "最終版"
    assert overlay.last_period(ps.found, slots["P/本体"]) == "最終版"


def test_nested_places_are_not_times():
    files = {"P/本番資料/Svc/A.md": "x", "P/改修/3期/変更一覧.csv": _clist("3期", "本番資料"),
             **{f"P/改修/{n}/Svc/A.md": "x" for n in ("2期", "3期", "4期")}}
    m = overlay.effective_map(_found(files), sorted(files))
    assert "P/改修" not in m.at and "P/改修" not in m.unordered


def test_nodes_spanning_several_files_get_no_latest_mark():
    class B:
        pass
    ps = _ps(OV)
    emap = overlay.effective_map(ps, _rels(OV))
    b = B()
    b.nodes = {"d": {"path": K + "2024年度/src/PGMA.cbl", "membership_paths": [K + "2024年度/src/PGMA.cbl"]},
               "f": {"path": K + "2024年度/src/PGMA.cbl"}}
    overlay.mark_latest_nodes(b, emap)
    assert "latest" not in b.nodes["d"] and b.nodes["f"]["latest"] is False


def test_nearest_keeps_ties_ambiguous_and_picks_the_only_closest():
    defs = {("Copybook", "C"): ["a/x/C.cpy", "a/y/C.cpy", "a/y/z/C.cpy", "b/C.cpy"]}
    assert resolve_nearest(defs, "Copybook", "C", "a/y/P.cbl") == ("a/y/C.cpy", "")
    assert resolve_nearest(defs, "Copybook", "C", "a/P.cbl") == (None, "ambiguous")
    assert resolve_nearest(defs, "Copybook", "C", "c/P.cbl") == (None, "cross_scope")
