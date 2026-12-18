"""期の重ね合わせの明示の削除: 変更一覧の削除の行を最新の時点の対応表で当て、最新の見え方からだけ外す（過去の見え方は保つ）。"""
from __future__ import annotations

import shutil
from pathlib import Path

from sherpa.ingest.graph import build as gbuild

ROOT = Path(__file__).resolve().parents[2]
OV = ROOT / "fixtures" / "period-overlay"
W = "w"
K = "販売管理/基幹/"
HEAD26 = "2026年度 の変更一覧（基準: 2025年度）\n変更,src/PGMA.cbl\n"
HEAD25 = "2025年度 の変更一覧（基準: 2024年度）\n変更,src/PGMB.cbl\n追加,src/PGMD.cbl\n"


def _cid(rel: str, name: str) -> str:
    return f"module:{W}:{K}{rel}#{name}"


B24, B25, A24, A26 = _cid("2024年度/src/PGMB.cbl", "PGMB"), _cid("2025年度/src/PGMB.cbl", "PGMB"), \
    _cid("2024年度/src/PGMA.cbl", "PGMA"), _cid("2026年度/src/PGMA.cbl", "PGMA")
E24 = _cid("2024年度/src/PGME.cbl", "PGME")
JOBA = f"batch:{W}:{K}2024年度/jcl/JOBA.jcl#JOBA"


def _build(tmp_path, changes: dict):
    root = tmp_path / "kb"
    shutil.copytree(OV, root)
    for rel, text in changes.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    files = sorted((p, p.relative_to(root).as_posix()) for p in root.rglob("*") if p.is_file())
    nodes, edges, _flags = gbuild.build_world(str(root), W, files=files)
    return {n["cid"]: n for n in nodes}, edges


def _views(edges, src, dst):
    hit = [e.get("views") for e in edges if e["src"] == src and e["dst"] == dst]
    return hit[0] if hit else "missing"


def _latest_touching(edges, cid):
    return [(e["src"], e["dst"]) for e in edges if cid in (e["src"], e["dst"]) and "latest" in (e.get("views") or ["latest"])]


def test_deleted_file_leaves_only_the_latest_view(tmp_path):
    nodes, edges = _build(tmp_path, {K + "2026年度/変更一覧.csv": HEAD26 + "削除,src/PGMB.cbl\n"})
    assert (nodes[B25].get("latest"), nodes[B25].get("latest_basis")) == (False, "deleted")
    assert (nodes[B24].get("latest"), nodes[B24].get("latest_basis")) == (False, None)
    assert _views(edges, B25, A24) == ["period"]
    assert _views(edges, JOBA, B24) == ["period"]
    assert _views(edges, B25, A26) == "missing" and _views(edges, JOBA, B25) == "missing"
    assert _latest_touching(edges, B25) == []


def test_delete_row_in_an_earlier_year_holds_until_the_file_is_placed_again(tmp_path):
    nodes, _edges = _build(tmp_path, {K + "2025年度/変更一覧.csv": HEAD25 + "削除,src/PGME.cbl\n"})
    assert (nodes[E24].get("latest"), nodes[E24].get("latest_basis")) == (False, "deleted")
    again, _e = _build(tmp_path / "again", {K + "2025年度/変更一覧.csv": HEAD25 + "削除,src/PGME.cbl\n",
                                            K + "2026年度/src/PGME.cbl": "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. PGME.\n"})
    assert again[_cid("2026年度/src/PGME.cbl", "PGME")].get("latest") is True
    assert again[E24].get("latest") is False and again[E24].get("latest_basis") is None


def test_placed_file_wins_over_its_own_delete_row_and_other_systems_are_untouched(tmp_path):
    nodes, _edges = _build(tmp_path, {K + "2026年度/変更一覧.csv": HEAD26 + "削除,src/PGMA.cbl\n削除,../../../会計/src/PGMA.cbl\n"})
    assert nodes[A26].get("latest") is True
    assert nodes.get(f"module:{W}:会計/src/PGMA.cbl#PGMA", {}).get("latest_basis") != "deleted"

D25 = _cid("2025年度/src/PGMD.cbl", "PGMD")


def test_file_only_missing_from_the_latest_year_stays_inherited(tmp_path):
    nodes, _edges = _build(tmp_path, {})
    assert (nodes[B25].get("latest"), nodes[B25].get("latest_basis")) == (True, "inherited")


def test_absolute_path_row_is_not_read_as_a_path_under_the_list(tmp_path):
    nodes, _edges = _build(tmp_path, {K + "2026年度/変更一覧.csv": HEAD26 + "削除,/src/PGMB.cbl\n"})
    assert nodes[B25].get("latest_basis") == "inherited"


def test_deleted_version_stays_period_only_when_the_latest_rebuild_is_skipped(tmp_path):
    prog = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. X.\n"
    nodes, edges = _build(tmp_path, {K + "2026年度/変更一覧.csv": HEAD26 + "削除,src/PGMD.cbl\n",
                                     K + "X.cbl": prog, K + "2024年度/X.cbl": prog})
    assert nodes[D25].get("latest_basis") == "deleted"
    touching = [e.get("views") for e in edges if D25 in (e["src"], e["dst"]) and e["type"] in ("INVOKES", "COPIES", "ACCESSES")]
    assert touching and all(v == ["period"] for v in touching)


def _stage_tree(tmp_path) -> tuple:
    root = tmp_path / "kb"
    prog = "       IDENTIFICATION DIVISION.\n       PROGRAM-ID. {n}.\n       PROCEDURE DIVISION.\n{c}"
    files = {
        "会員/オンライン/第一次開発/src/MAIN.cbl": prog.format(n="MAIN", c="           CALL 'SUBA'.\n"),
        "会員/オンライン/第一次開発/src/SUBA.cbl": prog.format(n="SUBA", c=""),
        "会員/オンライン/第二次開発/変更一覧.csv": "第二次開発 の変更一覧（基準: 第一次開発）\n変更,src/MAIN.cbl\n",
        "会員/オンライン/第二次開発/src/MAIN.cbl": prog.format(n="MAIN", c="           CALL 'SUBA'.\n"),
        "会員/オンライン/第三次開発/変更一覧.csv": "第三次開発 の変更一覧（基準: 第二次開発）\n削除,src/SUBA.cbl\n",
        "会員/オンライン/第三次開発/src/NEW.cbl": prog.format(n="NEW", c=""),
        "請求/オンライン/第一次開発/src/SUBA.cbl": prog.format(n="SUBA", c=""),
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    files = sorted((p, p.relative_to(root).as_posix()) for p in root.rglob("*") if p.is_file())
    nodes, edges, _flags = gbuild.build_world(str(root), W, files=files)
    return {n["cid"]: n for n in nodes}, edges


def test_development_stages_are_periods_and_deletion_stays_inside_its_top_folder(tmp_path):
    nodes, edges = _stage_tree(tmp_path)
    suba = f"module:{W}:会員/オンライン/第一次開発/src/SUBA.cbl#SUBA"
    main2 = f"module:{W}:会員/オンライン/第二次開発/src/MAIN.cbl#MAIN"
    other = f"module:{W}:請求/オンライン/第一次開発/src/SUBA.cbl#SUBA"
    assert (nodes[suba].get("latest"), nodes[suba].get("latest_basis")) == (False, "deleted")
    assert (nodes[main2].get("latest"), nodes[main2].get("latest_basis")) == (True, "inherited")
    assert nodes[other].get("latest_basis") != "deleted"
    assert [e.get("views") for e in edges if e["src"] == main2 and e["dst"] == suba] == [["period"]]
