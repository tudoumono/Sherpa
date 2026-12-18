"""部品 `sherpa.ingest.runs` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import logging
import pathlib

from sherpa.ingest import runs

_DIR = pathlib.Path(runs.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"


def _top_level_names(path: pathlib.Path) -> set[str]:
    out: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out.update(n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name))
    return out


def test_top_level_names_have_exactly_one_home():
    """部品の最上位の名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（import で入る名前も同じ）。
    ロガー `_log` は各モジュールが同じ物を持つので除く。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_DIR / f"{m}.py") - {"_log"}:
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 95
    loaded = {m: importlib.import_module(f"sherpa.ingest.runs.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_owner_patch_reaches_readers_inside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の中の読み手に届き、戻すと元に戻る（関数・定数・import で入っていた名前）。"""
    from sherpa.ingest.runs import change_sync, es_step, full_run, graph_reflect, rag_rewrite, run_state, stage_progress

    change_src = pathlib.Path(change_sync.__file__).read_text(encoding="utf-8")
    assert "full_run._run_locked(" in change_src and "full_run.world_state(" in change_src
    assert "es_step.index_world_with_human_md_holdback(" in pathlib.Path(rag_rewrite.__file__).read_text(encoding="utf-8")
    assert "graph_reflect.build_world_graph(" in pathlib.Path(full_run.__file__).read_text(encoding="utf-8")
    assert "stage_progress._PROGRESS_FILE_INTERVAL" in pathlib.Path(run_state.__file__).read_text(encoding="utf-8")
    before = (full_run._run_locked, full_run.world_state, es_step.index_world_with_human_md_holdback,
              graph_reflect.build_world_graph, stage_progress._PROGRESS_FILE_INTERVAL)
    fake = object()
    monkeypatch.setattr(full_run, "_run_locked", fake)
    monkeypatch.setattr(full_run, "world_state", fake)
    monkeypatch.setattr(es_step, "index_world_with_human_md_holdback", fake)
    monkeypatch.setattr(graph_reflect, "build_world_graph", fake)
    monkeypatch.setattr(stage_progress, "_PROGRESS_FILE_INTERVAL", 1)
    assert change_sync.full_run._run_locked is fake and change_sync.full_run.world_state is fake
    assert rag_rewrite.es_step.index_world_with_human_md_holdback is fake
    assert full_run.graph_reflect.build_world_graph is fake and run_state.stage_progress._PROGRESS_FILE_INTERVAL == 1
    assert vars(full_run)["world_state"] is fake
    monkeypatch.undo()
    assert before == (full_run._run_locked, full_run.world_state, es_step.index_world_with_human_md_holdback,
                      graph_reflect.build_world_graph, stage_progress._PROGRESS_FILE_INTERVAL)


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所への差し替えが、部品の外の読み手（受付時の進み具合・取り込みの依頼の実行・中断した取り込みの再開・
    変更検知つきの更新）に届く（関数・定数）。"""
    from sherpa import world_admin_service
    from sherpa.ingest import background, jobs, resume
    from sherpa.ingest.runs import change_sync, full_run, stage_progress
    from sherpa.routers.world_admin import base

    monkeypatch.setattr(stage_progress, "STAGE_LABELS", {"accepted": "受付-patched"})
    assert base._initial_progress()["stage_label"] == "受付-patched"
    seen: list = []
    monkeypatch.setattr(background, "submit", lambda *a, **k: seen.append(k["progress"]["stage_label"]) or (1, False))
    assert resume._start_sync("w") is True and seen == ["受付-patched"]
    monkeypatch.setattr(full_run, "rerun", lambda world, run_id=None: seen.append(("rerun", world, run_id)))
    jobs._rerun("w", {}, 7)
    monkeypatch.setattr(change_sync, "sync", lambda world, **k: {"status": "unchanged", "op": k["op"]})
    assert world_admin_service._sync("w", failure_message="x", op="refresh") == {"status": "unchanged", "op": "refresh"}
    assert seen == ["受付-patched", ("rerun", "w", 7)]


def test_every_part_logs_to_the_same_logger():
    """ロガーは、部品のどのモジュールも同じ 1 つ（取り込みの進み具合のログ）。"""
    expected = logging.getLogger("sherpa.ingest.convert")
    for m in _MODULES:
        module = importlib.import_module(f"sherpa.ingest.runs.{m}")
        assert vars(module).get("_log", expected) is expected, m

