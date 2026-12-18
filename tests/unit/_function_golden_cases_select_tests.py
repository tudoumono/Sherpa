"""`scripts/gate_slice.py::select_tests` の出力の固定のケース（一時フォルダに試験の木を作り、`SelectionResult` の全欄を記録する）。"""
from __future__ import annotations

import dataclasses
from pathlib import Path

_SLOW = "import pytest\n@pytest.mark.slow\ndef test_x(): pass\n"
_OLD = "tests/unit/test_old_thing.py"


def _gate_slice():
    import scripts.gate_slice as gate_slice
    return gate_slice


def targets():
    return [_gate_slice()]


def _make(root: Path, files) -> None:
    for f in files:
        path, content = (f, "") if isinstance(f, str) else f
        p = root / path
        if path.endswith("/"):
            p.mkdir(parents=True, exist_ok=True)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")


def _record(result) -> dict:
    return {f.name: getattr(result, f.name) for f in dataclasses.fields(result)}


def _select(tmp: Path, files, changed, *, deleted=(), msg="通常のコミット", tests_root=None, **kw) -> dict:
    _make(tmp, files)
    result = _gate_slice().select_tests(list(changed), deleted_test_files=list(deleted), head_commit_message=msg,
                                        repo_root=tmp, tests_root=tests_root, **kw)
    return _record(result)


def _case(files, changed, **kw):
    return lambda tmp: _select(tmp, files, changed, **kw)


def _outside_tests_root(tmp: Path) -> dict:
    repo, outside = tmp / "repo", tmp / "outside_tests"
    repo.mkdir()
    _make(outside, ["unit/test_worlds.py", ("unit/test_uses.py", "from sherpa import worlds\n")])
    return _select(repo, [], ["sherpa/worlds.py"], tests_root=outside)


_TABLE_TESTS = ["tests/unit/test_worlds.py", "tests/api/test_worlds_api.py", "tests/unit/test_world_graph.py",
                "tests/unit/test_codex_mcp.py", "tests/unit/test_agents_seams.py", "tests/api/test_chat_api.py",
                "tests/contract/test_mirror_contract.py", "tests/e2e/test_settings_ui.py", "tests/e2e/test_chat_ui.py",
                "tests/unit/test_docs_gates.py", "tests/unit/test_check_sizes.py"]
_GOLDEN_TESTS = ["tests/unit/test_world_graph_golden.py", "tests/unit/test_derived_golden.py",
                 "tests/unit/test_render_golden.py", "tests/unit/test_usage_sql_golden.py", "tests/api/test_usage_golden.py",
                 "tests/api/test_usage_stats.py"]

CASES = {
    "table_rules_mixed": _case(
        _TABLE_TESTS,
        ["sherpa/worlds.py", "sherpa/ingest/world_graph.py", "sherpa/providers/codex/mcp.py", "sherpa/routers/chat.py",
         "web/settings.js", "web/chat/render.js", "docs/09-x.md", "CLAUDE.md", "scripts/check_sizes.py",
         "scripts/size_baseline.txt", "sherpa/worlds.py"]),
    "router_without_own_test": _case(["tests/contract/test_mirror_contract.py", "tests/api/test_other_api.py"],
                                     ["sherpa/routers/documents.py"]),
    "web_page_without_test": _case(["tests/e2e/test_settings_ui.py"], ["web/home.js", "web/settings.css"]),
    "docs_without_gate_test": _case(["tests/unit/test_other.py"], ["docs/a.md", "README.MD"]),
    "golden_tables": _case(
        _GOLDEN_TESTS,
        ["scripts/graph_golden.py", "scripts/derived_golden.py", "sherpa/ingest/rag_render/chunks.py",
         "scripts/usage_golden.py", "sherpa/store/usage_agg/rounds.py"]),
    "import_reverse_lookup": _case(
        [("tests/unit/test_uses_helper.py", "import sherpa.foo.bar\n"),
         ("tests/unit/test_uses_multiline.py", "from sherpa.foo import (\n    bar,\n    baz,\n)\n"),
         ("tests/unit/test_uses_star.py", "from sherpa.foo import *\n"),
         ("tests/unit/test_relative.py", "from . import bar\n"),
         ("tests/unit/test_es_meta.py", "from sherpa.es import bulk\n"),
         ("tests/api/test_bar_api.py", "from sherpa.foo.bar import x\n"),
         "tests/unit/test_other.py"],
        ["sherpa/foo/bar.py", "sherpa/es/bulk.py"]),
    "component_reverse_lookup": _case(
        [("scripts/arch_rules.toml", '[components."sherpa.es"]\nallow = []\n'),
         ("tests/unit/test_es_bulk.py", "from sherpa.es import bulk\n"),
         ("tests/unit/test_es_search.py", "from sherpa.es import search\n"),
         ("tests/unit/test_es_top.py", "import sherpa.es\n"),
         ("tests/unit/_es_helper.py", "from sherpa.es import base\n"),
         ("tests/unit/test_esx.py", "from sherpa import esx\n"),
         "tests/unit/test_other.py"],
        ["sherpa/es/bulk.py", "sherpa/es/__init__.py"]),
    "changed_test_selects_importers": _case(
        [("tests/unit/test_convert.py", "def _helper(): pass\n"),
         ("tests/unit/test_convert_slow.py", "import pytest\nfrom test_convert import _helper\npytestmark = pytest.mark.slow\n"),
         ("tests/api/test_convert_api.py", "import test_convert as H\n"),
         ("tests/unit/test_convert_image.py", "from tests.unit.test_convert import _helper\n"),
         ("tests/unit/test_convert_pages.py", "from tests.unit import test_convert\n"),
         "tests/unit/test_other.py"],
        ["tests/unit/test_convert.py"]),
    "reverse_lookup_hits_shared_helpers": _case(
        [("tests/_world_registry.py", "from sherpa import es_publish\nfrom sherpa import worlds\n"),
         ("tests/conftest.py", "from sherpa import es_publish\n"),
         ("tests/unit/_unit_helper.py", "from sherpa import worlds\n"),
         ("tests/api/conftest.py", "from sherpa import worlds\n"),
         "tests/unit/test_other.py", "tests/contract/"],
        ["sherpa/worlds.py", "sherpa/es_publish.py"]),
    "shared_fixture_changed": _case(["tests/unit/test_x.py"],
                                    ["tests/conftest.py", "tests/_world_setup.py", "tests/_world_setup.py"]),
    "subdir_conftest_helper_goldens": _case(
        ["tests/api/test_x_api.py", "tests/api/_common.py", "tests/unit/test_y.py"],
        ["tests/api/conftest.py", "tests/api/_common.py", "tests/unit/goldens/some.json", "tests/unit/helper_notest.py"]),
    "registry_config_infra": _case(
        ["tests/unit/test_settings.py", "tests/unit/test_system.py", "tests/api/test_system_api.py"],
        ["sherpa/providers/__init__.py", "sherpa/ingest/analyzers/registry.py", "sherpa/ingest/derived/arms_state.py",
         "sherpa/store/settings.py", "sherpa/routers/system.py", "sherpa/startup/env_seed.py", ".env.example",
         "pyproject.toml", "Makefile", "requirements-dev.txt", "tools/requirements.txt", "sherpa/x/MyRegistry.py"]),
    "every_reason_in_order": _case(
        [("tests/_shared.py", "from sherpa import worlds\n"), "tests/unit/test_x.py"],
        ["sherpa/worlds.py", "scripts/new_tool.py", "tests/conftest.py", "sherpa/a/__init__.py",
         "sherpa/store/settings.py", "Makefile"],
        deleted=[_OLD], msg="旧テストを退役"),
    "retirement_committed_without_reason": _case(
        ["tests/unit/test_worlds.py"], ["sherpa/worlds.py"],
        deleted=["tests/unit/test_b.py", _OLD, "scripts/not_a_test.py", _OLD], msg="旧テストを削除"),
    "retirement_bodies_and_uncommitted": _case(
        ["tests/unit/test_worlds.py"], ["sherpa/worlds.py"],
        deleted=["tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_c.py"], msg="旧テストを撤去",
        deleted_test_commit_bodies={"tests/unit/test_a.py": "退役の理由", "tests/unit/test_c.py": "整理のみ",
                                    "tests/unit/test_z.py": "退役"},
        uncommitted_deleted_test_files=["tests/unit/test_wip2.py", "tests/unit/test_wip.py", "docs/x.md",
                                        "tests/unit/test_a.py"]),
    "retirement_empty_body_does_not_fall_back": _case(
        ["tests/unit/test_worlds.py"], ["sherpa/worlds.py"], deleted=[_OLD], msg="旧テストを退役",
        deleted_test_commit_bodies={_OLD: ""}),
    "retirement_ok_only": _case(["tests/unit/test_worlds.py"], ["sherpa/worlds.py"],
                                deleted=[_OLD], msg="", deleted_test_commit_bodies={_OLD: "撤去"}),
    "retirement_uncommitted_only": _case(["tests/unit/test_worlds.py"], ["sherpa/worlds.py"], msg="退役",
                                         uncommitted_deleted_test_files=["tests/unit/test_wip.py"]),
    "nothing_changed": _case(["tests/unit/test_x.py"], []),
    "nothing_changed_but_deleted": _case(["tests/unit/test_x.py"], [], deleted=["tests/unit/test_gone.py"],
                                         msg="退役"),
    "syntax_error_test": _case([("tests/unit/test_broken.py", "def test_x(:\n    pass\n"),
                                ("tests/unit/test_ok.py", "from sherpa.foo import bar\n")], ["sherpa/foo/bar.py"]),
    "slow_area": _case([("tests/unit/test_stop_script.py", _SLOW), "tests/unit/test_scope.py",
                        ("tests/integration/test_store_real.py", _SLOW + "from sherpa import scope\n")],
                       ["tests/unit/test_stop_script.py", "sherpa/scope.py"]),
    "slow_area_through_escalation": _case([("tests/unit/sub/test_deep.py", _SLOW)], ["scripts/stop.sh"]),
    "areas_from_selected_suites": _case(
        [("tests/integration/test_store_real.py", "from sherpa.store import name_ledger\n"),
         ("tests/api/test_read_api.py", "from sherpa.parts.read.kb_tools import dispatch\n"),
         ("tests/e2e/test_ui_only.py", "")],
        ["sherpa/store/name_ledger.py", "sherpa/parts/read/kb_tools/dispatch.py", "tests/e2e/test_ui_only.py"]),
    "no_tests_root": _case([], ["sherpa/x.py", "web/x.js"]),
    "tests_root_outside_repo": _outside_tests_root,
}
