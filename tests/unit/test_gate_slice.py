"""`scripts/gate_slice.py::select_tests`（変更ファイル→該当テストの自動選択）の契約テスト。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import scripts.gate_slice as gate_slice
from scripts.gate_slice import plan_pytest_commands, select_tests


def _touch(path: Path, content: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _git_run(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _select(changed, root: Path, *, deleted=None, msg="通常のコミット", **kw):
    return select_tests(changed, deleted_test_files=deleted or [], head_commit_message=msg, repo_root=root, **kw)


def _make(root: Path, files):
    for f in files:
        path, content = (f, "") if isinstance(f, str) else f
        _touch(root / path, content)


# 対応表の規則と import 逆引き（昇格せず、期待のテストが選ばれる）
@pytest.mark.parametrize("files,changed,expected", [
    (["tests/unit/test_worlds.py", "tests/api/test_worlds_api.py"], ["sherpa/worlds.py"],
     ["tests/unit/test_worlds.py", "tests/api/test_worlds_api.py"]),
    (["tests/unit/test_world_graph.py"], ["sherpa/ingest/world_graph.py"], ["tests/unit/test_world_graph.py"]),
    (["tests/unit/test_codex_mcp.py", "tests/unit/test_agents_seams.py"], ["sherpa/providers/codex/mcp.py"],
     ["tests/unit/test_codex_mcp.py", "tests/unit/test_agents_seams.py"]),
    (["tests/api/test_chat_api.py", "tests/contract/test_mirror_contract.py"], ["sherpa/routers/chat.py"],
     ["tests/api/test_chat_api.py", "tests/contract"]),
    (["tests/e2e/test_settings_ui.py"], ["web/settings.js"], ["tests/e2e/test_settings_ui.py"]),
    (["tests/e2e/test_chat_ui.py"], ["web/chat/render.js"], ["tests/e2e/test_chat_ui.py"]),
    (["tests/unit/test_something.py"], ["tests/unit/test_something.py"], ["tests/unit/test_something.py"]),
    (["tests/unit/test_docs_gates.py"], ["docs/09-実装の現在地.md", "CLAUDE.md"], ["tests/unit/test_docs_gates.py"]),
    (["tests/unit/test_check_sizes.py"], ["scripts/check_sizes.py", "scripts/arch_rules.toml", "scripts/size_baseline.txt"],
     ["tests/unit/test_check_sizes.py"]),
    (["tests/unit/test_world_graph_golden.py"], ["scripts/graph_golden.py"],
     ["tests/unit/test_world_graph_golden.py"]),
    (["tests/unit/test_render_golden.py"], ["scripts/render_golden.py"], ["tests/unit/test_render_golden.py"]),
    (["tests/unit/test_render_golden.py"], ["sherpa/ingest/rag_render/api.py"], ["tests/unit/test_render_golden.py"]),
    (["tests/unit/test_context_golden.py"], ["scripts/context_golden.py"], ["tests/unit/test_context_golden.py"]),
    (["tests/unit/test_context_golden.py", "tests/unit/test_render_golden.py"], ["sherpa/ingest/doc_context/assemble.py"],
     ["tests/unit/test_context_golden.py", "tests/unit/test_render_golden.py"]),
    (["tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py"], ["scripts/usage_golden.py"],
     ["tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py"]),
    (["tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py", "tests/api/test_usage_stats.py"],
     ["sherpa/store/usage_agg/summary.py"],
     ["tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py", "tests/api/test_usage_stats.py"]),
    (["tests/unit/test_doc_read_golden.py"], ["scripts/doc_read_golden.py"], ["tests/unit/test_doc_read_golden.py"]),
    (["tests/unit/test_doctor_golden.py"], ["scripts/doctor_golden.py"], ["tests/unit/test_doctor_golden.py"]),
    ([("tests/unit/test_uses_helper.py", "import sherpa.foo.bar\n")], ["sherpa/foo/bar.py"],
     ["tests/unit/test_uses_helper.py"]),
    ([("tests/unit/test_uses_helper2.py", "from sherpa.ingest import world_graph\n")], ["sherpa/ingest/world_graph.py"],
     ["tests/unit/test_uses_helper2.py"]),
    ([("tests/unit/test_uses_multiline.py", "from sherpa.foo import (\n    bar,\n    baz,\n)\n")], ["sherpa/foo/bar.py"],
     ["tests/unit/test_uses_multiline.py"]),   # 複数行の括弧付き import も AST で拾う
    (["tests/api/test_x.py"], ["tests/api/conftest.py"], ["tests/api"]),
    (["tests/unit/test_x.py"], ["tests/unit/goldens/some_fixture.json"], ["tests/unit"]),
    (["tests/api/test_x.py", "tests/api/_common.py"], ["tests/api/_common.py"], ["tests/api"]),
])
def test_selection_rules(tmp_path, files, changed, expected):
    _make(tmp_path, files)
    result = _select(changed, tmp_path)
    assert not result.escalated
    assert set(expected) <= set(result.selected)


# 昇格（全件へ広げる）条件
@pytest.mark.parametrize("changed,reason", [
    (["scripts/some_new_tool.py"], None),
    (["sherpa/providers/__init__.py"], None),
    (["sherpa/ingest/analyzers/registry.py"], None),
    (["sherpa/ingest/derived/arms_state.py"], None),
    (["sherpa/ingest/derived/guards.py"], None),
    (["sherpa/startup/env_seed.py"], "設定キー定義ファイルの変更: sherpa/startup/env_seed.py"),
    (["sherpa/startup/env_seed_prefs.py"], "設定キー定義ファイルの変更: sherpa/startup/env_seed_prefs.py"),
    (["sherpa/routers/system.py"], None),
    (["sherpa/routers/extras/settings.py"], "設定キー定義ファイルの変更: sherpa/routers/extras/settings.py"),
    (["sherpa/store/settings.py"], "sherpa/store/settings.py"),
    ([".env.example"], None), (["pyproject.toml"], None), (["Makefile"], None), (["requirements-dev.txt"], None),
    (["tests/conftest.py"], "共通フィクスチャ"),
    (["tests/_world_setup.py"], "共通フィクスチャ"),
    (["sherpa/worlds.py"], None),   # 対応表に一致しても対応する実テストが無ければ昇格
])
def test_escalation_conditions(tmp_path, changed, reason):
    result = _select(changed, tmp_path)
    assert result.escalated
    if reason:
        assert any(reason in r for r in result.escalation_reasons)
    if changed == ["scripts/some_new_tool.py"]:
        assert set(result.selected) == {"tests/unit", "tests/contract"} and result.areas == {"e2e", "integration", "api"}


def test_escalation_keeps_selection_and_is_decided_per_file(tmp_path):
    _make(tmp_path, ["tests/api/test_chat_api.py", "tests/contract/test_mirror_contract.py", "tests/unit/test_bar.py"])
    result = _select(["sherpa/routers/chat.py", "scripts/unknown_tool.py"], tmp_path)
    assert result.escalated and {"tests/api/test_chat_api.py", "tests/contract", "tests/unit"} <= set(result.selected)
    # 別ファイルの選択成功が、実テストの無いファイルの昇格を隠さない
    result = _select(["sherpa/foo/bar.py", "sherpa/worlds.py"], tmp_path)
    assert result.escalated and any("sherpa/worlds.py" in r for r in result.escalation_reasons)
    assert "tests/unit/test_bar.py" in result.selected
    # router 固有のテストが無ければ、無条件で足す contract 候補があっても昇格する（selected には残す）
    result = _select(["sherpa/routers/documents.py"], tmp_path)
    assert result.escalated and any("sherpa/routers/documents.py" in r for r in result.escalation_reasons)
    assert "tests/contract" in result.selected


def test_areas_and_structural_candidates(tmp_path):
    _make(tmp_path, ["tests/e2e/test_home_ui.py", "tests/api/test_worlds_api.py",
                     "tests/unit/test_world_admin_service.py", "tests/unit/test_scope.py"])
    result = _select(["web/home.js", "sherpa/ingest/world_graph.py", "sherpa/routers/world_admin/base.py"], tmp_path)
    assert {"e2e", "integration", "api"} <= result.areas
    result = _select(["sherpa/world_admin_service.py", "sherpa/scope.py"], tmp_path)
    assert not result.escalated and "integration" in result.areas
    matched, candidates = gate_slice._structural_candidates("tests/api/conftest.py")
    assert matched and ("self", "tests/api/conftest.py") not in candidates and ("dir", "api") in candidates


def test_slow_area_follows_the_selected_unit_and_contract_tests(tmp_path):
    """選んだ単体・契約のテストに印 slow があれば、マージのゲートへ slow の領域が渡る（全件へ昇格したときも同じ）。"""
    slow = "import pytest\n@pytest.mark.slow\ndef test_x(): pass\n"
    _make(tmp_path, [("tests/unit/test_stop_script.py", slow), ("tests/unit/test_scope.py", ""),
                     ("tests/integration/test_store_real.py", slow)])
    assert "slow" in _select(["tests/unit/test_stop_script.py"], tmp_path).areas
    assert "slow" not in _select(["sherpa/scope.py"], tmp_path).areas
    assert "slow" not in _select(["tests/integration/test_store_real.py"], tmp_path).areas
    result = _select(["scripts/stop.sh"], tmp_path)
    assert result.escalated and "slow" in result.areas


def test_change_inside_es_parts_selects_tests_that_import_the_module_and_passes_the_integration_area(tmp_path):
    """部品へ分けたモジュール（`sherpa/es/`）を変えたら、そのモジュールを import しているテストを選び、結合の領域も渡す。"""
    _make(tmp_path, [("scripts/arch_rules.toml", '[components."sherpa.es"]\nallow = []\n'),
                     ("tests/unit/test_es_meta.py", "from sherpa.es import bulk\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/es/bulk.py"], tmp_path)
    assert result.selected == ["tests/unit/test_es_meta.py"] and not result.escalated
    assert "integration" in result.areas


def test_change_inside_a_component_selects_tests_that_import_any_module_of_it(tmp_path):
    """`arch_rules.toml` の部品の中を変えたら、その部品のどれかのモジュールを import しているテストを足す（未知の場所の判定には数えない）。"""
    _make(tmp_path, [("scripts/arch_rules.toml", '[components."sherpa.parts"]\nallow = []\n'),
                     ("tests/unit/test_direct.py", "from sherpa.parts import search\n"),
                     ("tests/unit/test_sub.py", "import sherpa.parts.base as b\n"),
                     ("tests/unit/test_top.py", "from sherpa import parts\n"),
                     ("tests/unit/test_near.py", "from sherpa import parts_extra\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/parts/build.py"], tmp_path)
    assert result.selected == ["tests/contract", "tests/unit", "tests/unit/test_direct.py", "tests/unit/test_sub.py",
                               "tests/unit/test_top.py"]
    assert result.escalated and result.file_reasons["sherpa/parts/build.py"] == ["e:部品の逆引き", "c:未知の場所"]
    result = _select(["sherpa/parts/search.py"], tmp_path)
    assert result.selected == ["tests/unit/test_direct.py", "tests/unit/test_sub.py", "tests/unit/test_top.py"]
    assert not result.escalated


def test_change_inside_render_parts_selects_the_render_goldens(tmp_path):
    """描画の部品（`sherpa/ingest/rag_render/`）を変えたら、描画の固定の試験と、変えたモジュールを import しているテストを選ぶ。"""
    _make(tmp_path, [("tests/unit/test_render_golden.py", "def test_x():\n    from sherpa.ingest.rag_render import api\n"),
                     ("tests/unit/test_evidence_render_kv.py", "from sherpa.ingest.rag_render import chunks as R\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/ingest/rag_render/chunks.py"], tmp_path)
    assert result.selected == ["tests/unit/test_evidence_render_kv.py", "tests/unit/test_render_golden.py"]
    assert not result.escalated


def test_change_inside_context_parts_selects_the_context_and_render_goldens(tmp_path):
    """文脈の部品（`sherpa/ingest/doc_context/`）を変えたら、文脈と描画の固定の試験と、変えたモジュールを import しているテストを選ぶ。"""
    _make(tmp_path, ["tests/unit/test_context_golden.py", "tests/unit/test_render_golden.py",
                     ("tests/unit/test_context_ir_store.py", "from sherpa.ingest.doc_context import regions\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/ingest/doc_context/regions.py"], tmp_path)
    assert result.selected == ["tests/unit/test_context_golden.py", "tests/unit/test_context_ir_store.py",
                               "tests/unit/test_render_golden.py"]
    assert not result.escalated and "integration" in result.areas


_WORLDS_ROUTER_TESTS = ["tests/contract/test_openapi_contract.py", "tests/unit/test_api_surface.py",
                        "tests/unit/test_world_admin_parts_boundary.py", "tests/unit/test_worlds_router_golden.py"]


def test_change_to_worlds_router_parts_selects_the_goldens_and_importing_tests(tmp_path):
    """資料フォルダの管理のエンドポイントの部品（`sherpa/routers/world_admin/`）を変えたら、出力の固定・境界・ルートの並びの試験と、変えたモジュールを import しているテストを選ぶ。"""
    _make(tmp_path, [*_WORLDS_ROUTER_TESTS,
                     ("tests/unit/test_ingest_summary_x.py", "from sherpa.routers.world_admin import run_summary\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/routers/world_admin/run_summary.py"], tmp_path)
    assert result.selected == sorted({*_WORLDS_ROUTER_TESTS, "tests/unit/test_ingest_summary_x.py"})
    assert not result.escalated and "api" in result.areas
    assert _select(["scripts/worlds_router_golden.py"], tmp_path).selected == ["tests/unit/test_worlds_router_golden.py"]


def _make_usage_tests(root: Path) -> None:
    _make(root, ["tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py", "tests/api/test_usage_stats.py",
                 ("tests/unit/test_usage_round_stats.py", "from sherpa.store.usage_agg import rounds as U\n"),
                 ("tests/unit/test_store_usage_events_timeout.py", "from sherpa.store import usage_events\n"),
                 ("tests/unit/test_other.py", "")])


def test_change_inside_usage_parts_selects_the_usage_goldens_and_usage_tests(tmp_path):
    """利用統計の部品（`sherpa/store/usage_agg/`）を変えたら、SQL の流れと戻り値の固定・利用統計の試験と、変えたモジュールを import しているテストを選ぶ。"""
    _make_usage_tests(tmp_path)
    result = _select(["sherpa/store/usage_agg/rounds.py"], tmp_path)
    assert result.selected == ["tests/api/test_usage_golden.py", "tests/api/test_usage_stats.py",
                               "tests/unit/test_usage_round_stats.py", "tests/unit/test_usage_sql_golden.py"]
    assert not result.escalated and "api" in result.areas


_DOC_READ_TESTS = ["tests/unit/test_doc_read_golden.py", "tests/unit/test_doc_reader_fixes.py",
                   "tests/unit/test_doc_readers.py", "tests/unit/test_mcp_tool_deadline.py", "tests/unit/test_pdf_page_image.py"]


def test_change_to_doc_reader_parts_selects_the_read_goldens_and_reader_tests(tmp_path):
    """原本の読み取りの部品（`sherpa/original_read/`）を変えたら、読み取りの出力の固定・今ある読み取りの試験
    （名前の glob に当たらない `test_doc_reader_fixes.py` を含む）と、変えたモジュールを import しているテストを選ぶ。"""
    _make(tmp_path, [*_DOC_READ_TESTS, ("tests/unit/test_read_tools.py", "from sherpa.original_read import xlsx\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["sherpa/original_read/xlsx.py"], tmp_path)
    assert result.selected == sorted(_DOC_READ_TESTS + ["tests/unit/test_read_tools.py"])
    assert not result.escalated


_DOCTOR_TESTS = ["tests/contract/test_doctor_integration.py", "tests/unit/test_collect_diagnostics.py",
                 "tests/unit/test_doctor_checks.py", "tests/unit/test_doctor_golden.py", "tests/unit/test_embed_dim_paths.py",
                 "tests/unit/test_required_tools.py"]


def test_change_to_doctor_checks_selects_the_doctor_goldens_and_doctor_tests(tmp_path):
    """環境の診断の実行の入口（`scripts/doctor_checks.py`）を変えたら、診断の出力の固定と、診断を読む今ある試験を選ぶ
    （`scripts/` は import 逆引きの対象外のため対応表で選ぶ・未知の場所へ昇格しない）。"""
    _make(tmp_path, [*_DOCTOR_TESTS, ("tests/unit/test_other.py", "")])
    result = _select(["scripts/doctor_checks.py"], tmp_path)
    assert result.selected == sorted(_DOCTOR_TESTS)
    assert not result.escalated


@pytest.mark.parametrize("changed,own", [
    ("sherpa/store/turn_metrics.py", ["tests/unit/test_turn_metrics.py"]),
    ("sherpa/folder_tree.py", ["tests/unit/test_folder_tree.py"]),
    ("scripts/function_golden.py", []),
])
def test_change_to_a_fixed_function_selects_the_function_golden(tmp_path, changed, own):
    """出力を固定した関数のファイルか固定の道具を変えたら、関数の出力の固定の試験を選ぶ（未知の場所へ昇格しない）。"""
    _make(tmp_path, ["tests/unit/test_function_golden.py", "tests/unit/test_gate_slice.py",
                     "tests/unit/test_turn_metrics.py", "tests/unit/test_folder_tree.py", "tests/unit/test_other.py"])
    result = _select([changed], tmp_path)
    assert result.selected == sorted(["tests/unit/test_function_golden.py", *own])
    assert not result.escalated


def test_change_to_gate_slice_itself_still_escalates_to_the_full_suites(tmp_path):
    """選び方そのもの（`scripts/gate_slice.py`）の変更は、対応表で狭めず単体＋契約の全件へ昇格する。"""
    _make(tmp_path, ["tests/unit/test_function_golden.py", "tests/unit/test_gate_slice.py", "tests/contract/test_x.py"])
    result = _select(["scripts/gate_slice.py"], tmp_path)
    assert result.escalated
    assert {"tests/unit", "tests/contract"} <= set(result.selected)


def test_change_to_usage_events_does_not_select_the_usage_goldens(tmp_path):
    """`sherpa/store/usage_events.py` は利用統計の部品ではない（固定の試験を巻き込まない）。"""
    _make_usage_tests(tmp_path)
    result = _select(["sherpa/store/usage_events.py"], tmp_path)
    assert result.selected == ["tests/unit/test_store_usage_events_timeout.py"]


def test_changed_test_file_also_selects_the_tests_that_import_it(tmp_path):
    """テストファイルを変えたら、その補助関数を import している別のテストファイルも選ぶ（`*_slow.py`・別スイートを含む）。"""
    _make(tmp_path, [("tests/unit/test_convert.py", "def _helper(): pass\n"),
                     ("tests/unit/test_convert_slow.py", "import pytest\nfrom test_convert import _helper\npytestmark = pytest.mark.slow\n"),
                     ("tests/api/test_convert_api.py", "import test_convert as H\n"),
                     ("tests/unit/test_convert_image.py", "from tests.unit.test_convert import _helper\n"),
                     ("tests/unit/test_convert_pages.py", "from tests.unit import test_convert\n"),
                     ("tests/unit/test_other.py", "")])
    result = _select(["tests/unit/test_convert.py"], tmp_path)
    assert set(result.selected) == {"tests/unit/test_convert.py", "tests/unit/test_convert_slow.py", "tests/api/test_convert_api.py",
                                    "tests/unit/test_convert_image.py", "tests/unit/test_convert_pages.py"}
    assert not result.escalated and result.areas == {"slow", "api"}


def test_areas_follow_the_selected_suites_not_only_the_changed_paths(tmp_path):
    """`store/`・`parts/read/` の変更や試験ファイルだけの変更でも、選んだ結合・API・ブラウザの試験の領域がマージのゲートに渡る。"""
    _make(tmp_path, [("tests/integration/test_store_real.py", "from sherpa.store import name_ledger\n"),
                     ("tests/api/test_read_api.py", "from sherpa.parts.read.kb_tools import dispatch\n"),
                     ("tests/e2e/test_ui_only.py", "")])
    result = _select(["sherpa/store/name_ledger.py"], tmp_path)
    assert not result.escalated and result.areas == {"integration"}
    result = _select(["sherpa/parts/read/kb_tools/dispatch.py"], tmp_path)
    assert not result.escalated and result.areas == {"api"}
    assert _select(["tests/integration/test_store_real.py"], tmp_path).areas == {"integration"}
    assert _select(["tests/api/test_read_api.py"], tmp_path).areas == {"api"}
    assert _select(["tests/e2e/test_ui_only.py"], tmp_path).areas == {"e2e"}


def test_import_scan_skips_syntax_error_file_and_reports_it(tmp_path):
    _touch(tmp_path / "tests" / "unit" / "test_broken.py", "def test_x(:\n    pass\n")
    result = _select(["sherpa/foo/bar.py"], tmp_path)
    assert "tests/unit/test_broken.py" in result.import_scan_syntax_errors
    assert "tests/unit/test_broken.py" not in result.selected


def test_import_lookup_hit_on_shared_helper_expands_to_suite_not_bare_file(tmp_path):
    """逆引きが tests/_*.py（共通ヘルパ）に当たったら単独で渡さず全件へ広げる（収集 0 件で落ちるため）。"""
    _touch(tmp_path / "sherpa" / "worlds.py", "X = 1\n")
    _touch(tmp_path / "tests" / "_world_registry.py", "from sherpa import worlds\n")
    _touch(tmp_path / "tests" / "unit" / "test_other.py", "def test_a():\n    pass\n")
    (tmp_path / "tests" / "contract").mkdir()
    result = select_tests(["sherpa/worlds.py"], head_commit_message="", deleted_test_files=[], repo_root=tmp_path)
    assert "tests/_world_registry.py" not in result.selected
    assert {"tests/unit", "tests/contract"} <= set(result.selected)


# テスト削除の退役判定（削除コミット本文に退役語があること・未コミット削除は免除されない）
_OLD = "tests/unit/test_old_thing.py"


@pytest.mark.parametrize("kw,violation,escalated", [
    (dict(deleted=[_OLD], msg="旧テストを削除"), True, True),
    (dict(deleted=[_OLD], msg="旧テストを退役"), False, True),
    (dict(deleted=[_OLD], msg="旧テストを撤去"), False, True),
    (dict(deleted=["scripts/not_a_test.py"], msg="コミット本文に理由なし"), False, None),   # tests 外は対象外
    (dict(deleted=[_OLD], msg="通常のコミット（退役語なし）", bodies={_OLD: "旧テストを撤去"}), False, None),
    (dict(deleted=[_OLD], msg="旧テストを退役", bodies={_OLD: "整理のみ"}), True, None),   # HEAD 本文へ横流れさせない
    (dict(uncommitted=["tests/unit/test_wip.py"], msg="退役 理由あり"), True, True),
])
def test_deleted_tests_retirement_rule(tmp_path, kw, violation, escalated):
    extra = {}
    if "bodies" in kw:
        extra["deleted_test_commit_bodies"] = kw["bodies"]
    if "uncommitted" in kw:
        extra["uncommitted_deleted_test_files"] = kw["uncommitted"]
    result = _select(["sherpa/worlds.py"], tmp_path, deleted=kw.get("deleted"), msg=kw["msg"], **extra)
    assert result.retirement_violation == violation
    assert bool(result.retirement_reason) == violation
    if escalated:
        assert result.escalated and any("削除" in r for r in result.escalation_reasons)
    if kw.get("bodies") and violation:
        assert _OLD in result.retirement_reason
    if kw.get("uncommitted"):
        assert "未コミット" in result.retirement_reason


def test_deleted_commit_body_excludes_bodies_of_non_deleting_commits(tmp_path):
    repo = tmp_path
    _git_run(repo, "init", "-q", "-b", "main")
    _git_run(repo, "config", "user.email", "test@example.com")
    _git_run(repo, "config", "user.name", "Test")
    _touch(repo / "README.md", "base\n")
    _touch(repo / _OLD, "def test_x():\n    pass\n")
    _git_run(repo, "add", "-A")
    _git_run(repo, "commit", "-q", "-m", "initial")
    _git_run(repo, "checkout", "-q", "-b", "feature")
    _touch(repo / _OLD, "def test_x():\n    pass\n\n# 変更\n")
    _git_run(repo, "add", "-A")
    _git_run(repo, "commit", "-q", "-m", "退役概念の回帰テスト追加")   # 追加側の本文に退役語があっても数えない
    (repo / _OLD).unlink()
    _git_run(repo, "add", "-A")
    _git_run(repo, "commit", "-q", "-m", "テスト整理")
    changed, deleted, bodies, uncommitted, head_msg = gate_slice._gather_git_state(repo, "main")
    assert deleted == [_OLD] and "退役" not in bodies[_OLD] and "整理" in bodies[_OLD]
    result = select_tests(changed, deleted_test_files=deleted, deleted_test_commit_bodies=bodies,
                          uncommitted_deleted_test_files=uncommitted, head_commit_message=head_msg, repo_root=repo)
    assert result.retirement_violation and _OLD in (result.retirement_reason or "")


@pytest.mark.parametrize("line,changed,deleted", [
    ("RD tests/unit/test_old.py -> tests/unit/test_new.py", ["tests/unit/test_new.py", "tests/unit/test_old.py"],
     ["tests/unit/test_new.py"]),
    ("R  tests/unit/test_old.py -> tests/unit/test_new.py", ["tests/unit/test_new.py", "tests/unit/test_old.py"], []),
    (" D tests/unit/test_old.py", ["tests/unit/test_old.py"], ["tests/unit/test_old.py"]),
])
def test_parse_porcelain_status_line(line, changed, deleted):
    assert gate_slice._parse_porcelain_status_line(line) == (changed, deleted)


def test_git_helper_passes_core_quote_path_false(monkeypatch, tmp_path):
    captured = {}

    def fake_check_output(cmd, cwd, text):
        captured.update(cmd=cmd, cwd=cwd)
        return ""
    monkeypatch.setattr(gate_slice.subprocess, "check_output", fake_check_output)
    gate_slice._git(tmp_path, "status", "--porcelain")
    assert captured["cmd"][:3] == ["git", "-c", "core.quotePath=false"] and captured["cwd"] == tmp_path


def test_gate_budget_shows_result_line_and_nonzero_exit_when_pytest_fails(tmp_path):
    fake_py = tmp_path / "fake_python"
    fake_py.write_text("#!/usr/bin/env bash\nexit 2\n")
    fake_py.chmod(0o755)
    gate_budget_sh = Path(gate_slice.__file__).resolve().parent / "lib" / "gate_budget.sh"
    r = subprocess.run(["bash", "-c", f"set -euo pipefail\n. {gate_budget_sh}\ngate_run_unit_contract_budgeted '{fake_py}'\n"],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "単体+契約:" in r.stdout and "pytest 終了コード 2" in r.stdout


def test_plan_pytest_commands():
    py = [sys.executable, "-m", "pytest"]
    # 同名テストは別スイートごとに別プロセスへ分ける（ImportPathMismatchError の回避）・unit が先
    assert plan_pytest_commands(["tests/api/test_chat_turns.py", "tests/unit/test_chat_turns.py"]) == [
        [*py, "tests/unit/test_chat_turns.py", "-q"], [*py, "tests/api/test_chat_turns.py", "-q"]]
    assert plan_pytest_commands(["tests/unit/test_a.py", "tests/unit/test_b.py"]) == [
        [*py, "tests/unit/test_a.py", "tests/unit/test_b.py", "-q"]]
    assert plan_pytest_commands(["tests/unit", "tests/contract"]) == [[*py, "tests/unit", "-q"], [*py, "tests/contract", "-q"]]
    assert plan_pytest_commands([]) == []
    cmds = plan_pytest_commands(["tests/e2e/test_z.py", "tests/integration/test_y.py", "tests/api/test_x.py",
                                 "tests/contract/test_w.py", "tests/unit/test_v.py"])
    assert [c[3].split("/")[1] for c in cmds] == ["unit", "contract", "api", "integration", "e2e"]
    # 既知の順に無いスイートも落とさない
    joined = [" ".join(c) for c in plan_pytest_commands(["tests/e2e_live/test_live_flows.py", "tests/unit/test_x.py"])]
    assert "tests/unit/" in joined[0] and "tests/e2e_live/" in joined[-1]
