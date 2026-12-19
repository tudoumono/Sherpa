"""`scripts/ci/gate_refs.py`（参照の逆引き）と、それを使う `scripts/ci/gate_slice.py` の選択の契約テスト。"""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts.ci.gate_refs import RefIndex, only_re_exports
from scripts.ci.gate_slice import plan_pytest_commands, select_tests
from scripts.ci.gate_table import CRITICAL_FILES

REPO = Path(__file__).resolve().parents[2]
_ROOT_LINE = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n"


def _make(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def repo_refs():
    return RefIndex(REPO)


def _select(root: Path, changed: list[str], **kw):
    kw.setdefault("deleted_test_files", [])
    return select_tests(changed, head_commit_message="", repo_root=root, **kw)


@pytest.mark.parametrize("changed,text", [
    ("VERSION", _ROOT_LINE + 'V = (ROOT / "VERSION").read_text()\n'),
    ("scripts/lib/mem.sh", _ROOT_LINE + 'S = ROOT / "scripts" / "lib" / "mem.sh"\n'),
    ("scripts/lib/mem.sh", 'CMD = ". scripts/lib/mem.sh; run"\n'),
    ("scripts/bench/measure.py", _ROOT_LINE + 'def _load(name):\n    return ROOT / "scripts" / "bench" / f"{name}.py"\n_load("measure")\n'),
    ("sherpa/worlds.py", 'def test_x(monkeypatch):\n    monkeypatch.setattr("sherpa.worlds.get", None)\n'),
    ("sherpa/worlds.py", "def test_x():\n    from sherpa import worlds\n"),
])
def test_the_test_that_uses_the_file_is_selected_without_widening(tmp_path, changed, text):
    _make(tmp_path, {changed: "", "tests/unit/test_user.py": text, "tests/unit/test_other.py": ""})
    result = _select(tmp_path, [changed])
    assert result.selected == ["tests/unit/test_user.py"] and not result.escalated


def test_a_file_without_its_own_test_takes_the_tests_of_its_nearest_users(tmp_path):
    _make(tmp_path, {"sherpa/fit.py": "", "sherpa/tools.py": "from . import fit\n", "sherpa/server.py": "from . import tools\n",
                     "tests/unit/test_tools.py": "from sherpa import tools\n", "tests/unit/test_server.py": "from sherpa import server\n"})
    result = _select(tmp_path, ["sherpa/fit.py"])
    assert result.selected == ["tests/unit/test_tools.py"] and not result.escalated


def test_direct_users_are_followed_even_when_the_file_has_its_own_test(tmp_path):
    _make(tmp_path, {"sherpa/mask.py": "", "sherpa/reader.py": "from . import mask\n", "sherpa/pack/__init__.py": "from sherpa import mask\n",
                     "tests/unit/test_mask.py": "from sherpa import mask\n", "tests/unit/test_reader.py": "from sherpa import reader\n",
                     "tests/unit/test_pack.py": "from sherpa import pack\n"})
    result = _select(tmp_path, ["sherpa/mask.py"])
    assert result.selected == ["tests/unit/test_mask.py", "tests/unit/test_reader.py"] and not result.escalated


def test_an_entrance_with_its_own_logic_counts_as_a_user(tmp_path):
    _make(tmp_path, {"sherpa/limits.py": "", "sherpa/providers/__init__.py": "from sherpa import limits\ndef pick():\n    return limits.x()\n",
                     "tests/unit/test_limits.py": "", "tests/unit/test_no_send.py": "from sherpa import providers\nproviders.pick()\n"})
    assert _select(tmp_path, ["sherpa/limits.py"]).selected == ["tests/unit/test_limits.py", "tests/unit/test_no_send.py"]


def test_re_exports_written_as_a_group_are_followed_by_name_and_do_not_open_the_whole_package(tmp_path):
    """出し直しを `a, b = x.a, x.b` と書いた入口は、処理を持たない。使っている名前の試験だけを選ぶ。"""
    entrance = "from . import shares as _shares\nfrom .users import get_user\nadd_share, _limit = _shares.add_share, _shares._limit\n"
    far = {f"tests/integration/test_far{i}.py": "from sherpa import store\nstore.get_user()\n" for i in range(5)}
    _make(tmp_path, {"sherpa/store/__init__.py": entrance, "sherpa/store/shares.py": "", "sherpa/store/users.py": "", **far,
                     "tests/unit/test_shares.py": "from sherpa.store import shares\n",
                     "tests/integration/test_share_flow.py": "from sherpa import store\nstore.add_share()\n"})
    result = _select(tmp_path, ["sherpa/store/shares.py"])
    assert result.selected == ["tests/integration/test_share_flow.py", "tests/unit/test_shares.py"] and not result.escalated


@pytest.mark.parametrize("body,plain", [
    ('"""説明。"""\nfrom . import a\n__all__ = ["x"]\nx = a.x\ny, z = a.y, a.z\n(p, q) = [a.p, a.q]\n', True),
    ("from . import a\nx = a.make()\n", False), ("from . import a\nx, y = a.x, a.make()\n", False),
    ("from . import a\na.register(1)\n", False), ("from . import a\nif a.ON:\n    x = a.x\n", False),
    ("def f(): pass\n", False), ("from . import a\nx, y = a.pair\n", False), ("X = {}\n", False),
    ("from . import a\n__all__ = a.names()\n", False), ("from . import a\na.x = a.y\n", False), ("def broken(:\n", False),
])
def test_only_plain_re_exports_count_as_a_door(tmp_path, body, plain):
    (tmp_path / "m.py").write_text(body, encoding="utf-8")
    assert only_re_exports(tmp_path / "m.py") is plain


def test_heavy_suites_take_only_direct_tests_and_the_rest_goes_to_the_merge_gate(tmp_path):
    _make(tmp_path, {"sherpa/context.py": "", "sherpa/worlds.py": "from . import context\n",
                     "tests/_setup.py": "from sherpa import context\n", "tests/unit/test_context.py": "from sherpa import context\n",
                     "tests/unit/test_worlds.py": "from sherpa import worlds\n", "tests/api/test_worlds_api.py": "from sherpa import worlds\n",
                     "tests/integration/test_direct.py": "from sherpa import context\n", "tests/integration/test_far.py": "from sherpa import worlds\n",
                     "tests/integration/test_prepared.py": "from _setup import x\n"})
    result = _select(tmp_path, ["sherpa/context.py"])
    assert result.selected == ["tests/integration/test_direct.py", "tests/unit/test_context.py", "tests/unit/test_worlds.py"]
    assert result.areas == {"api", "integration"}


def test_changes_to_critical_files_keep_their_heavy_tests_in_the_lane(tmp_path):
    """秘密・外部送信・個人ファイル・削除に関わるファイルは、関係が間接の重い試験も検収で流す。"""
    for changed in ("sherpa/webhooks.py", "sherpa/reconcile.py", "sherpa/store/users.py", "sherpa/store/conversations.py", "sherpa/store/ledger_stage.py"):
        name = changed[len("sherpa/"):-3].replace("/", ".")
        _make(tmp_path, {changed: "", "sherpa/flow.py": f"import sherpa.{name}\n", "tests/unit/test_own.py": f"import sherpa.{name}\n",
                         "tests/integration/test_flow_real.py": "from sherpa import flow\n"})
        assert "tests/integration/test_flow_real.py" in _select(tmp_path, [changed]).selected


def test_every_critical_file_exists():
    """重要なファイルの一覧は、名前を変えたり分けたりしたときに一緒に直す。"""
    assert [f for f in sorted(CRITICAL_FILES) if not (REPO / f).is_file()] == []


def test_a_helper_that_prepares_a_heavy_suite_runs_one_test_of_it(tmp_path):
    _make(tmp_path, {"sherpa/context.py": "", "tests/_setup.py": "from sherpa import context\n", "tests/unit/test_context.py": "",
                     "tests/integration/test_a.py": "", "tests/integration/test_p1.py": "import _setup\n", "tests/integration/test_p2.py": "import _setup\n"})
    assert _select(tmp_path, ["sherpa/context.py"]).selected == ["tests/integration/test_p1.py", "tests/unit/test_context.py"]


def test_a_module_only_heavy_tests_reach_still_runs_them(tmp_path):
    _make(tmp_path, {"sherpa/deep.py": "", "sherpa/worlds.py": "from . import deep\n", "tests/integration/test_w.py": "from sherpa import worlds\n"})
    result = _select(tmp_path, ["sherpa/deep.py"])
    assert result.selected == ["tests/integration/test_w.py"] and not result.escalated
    _make(tmp_path, {"tests/integration/test_deep.py": "from sherpa import deep\n"})     # 直接の試験があっても、単体・契約が無ければ外さない
    assert _select(tmp_path, ["sherpa/deep.py"]).selected == ["tests/integration/test_deep.py", "tests/integration/test_w.py"]


def test_tests_added_to_every_router_do_not_hide_that_light_tests_are_missing(tmp_path):
    _make(tmp_path, {"sherpa/ext/jobs.py": '@router.get("/jobs")\ndef f(): pass\n', "sherpa/ext/other.py": '@router.get("/other")\ndef f(): pass\n',
                     "sherpa/worker.py": "from sherpa.ext import jobs\n", "tests/unit/test_api_surface.py": "", "tests/contract/test_c.py": "",
                     "tests/api/test_jobs.py": 'U = "/jobs"\n', "tests/api/test_other.py": 'U = "/other"\n', "tests/api/test_worker.py": "from sherpa import worker\n"})
    for changed in (["sherpa/ext/jobs.py"], ["sherpa/ext/jobs.py", "sherpa/ext/other.py"]):      # ほかの変更が先に同じ試験を選んでいても同じ
        assert {"tests/api/test_jobs.py", "tests/api/test_worker.py"} <= set(_select(tmp_path, changed).selected)


def test_an_entrance_that_registers_routes_by_importing_its_parts_is_not_a_door(tmp_path):
    _make(tmp_path, {"sherpa/ext/__init__.py": "from . import jobs\n", "sherpa/ext/jobs.py": '@router.get("/jobs")\ndef f(): pass\n',
                     "sherpa/kit/__init__.py": "from . import part\n", "sherpa/kit/part.py": "", "tests/unit/test_ext.py": "from sherpa import ext\n"})
    refs = RefIndex(tmp_path)
    assert not refs.is_door("sherpa/ext/__init__.py") and refs.is_door("sherpa/kit/__init__.py")
    assert _select(tmp_path, ["sherpa/ext/__init__.py"]).escalated


@pytest.mark.parametrize("entrance,door", [("sherpa/store/__init__.py", True), ("sherpa/ext/__init__.py", False), ("sherpa/providers/__init__.py", False),
                                           ("sherpa/routers/extras/__init__.py", False), ("sherpa/routers/world_admin/__init__.py", False),
                                           ("sherpa/ingest/analyzers/__init__.py", False)])
def test_the_entrances_of_this_repository(entrance, door, repo_refs):
    assert repo_refs.is_door(entrance) is door


@pytest.mark.parametrize("changed", ["sherpa/store/db.py", "sherpa/store/schema_accounts.py"])
def test_the_stored_format_always_runs_the_api_and_integration_suites(changed, repo_refs):
    assert {"tests/api", "tests/integration"} <= set(_select(REPO, [changed], refs=repo_refs).selected)


_CONFTEST = "import pytest\n@pytest.fixture(autouse=True)\ndef _always(): pass\n@pytest.fixture\ndef kinds(): return 1\n"


@pytest.mark.parametrize("after,selected", [
    (_CONFTEST + "@pytest.fixture\ndef fresh(): return 2\n", ["tests/unit/test_fresh.py"]),
    (_CONFTEST.replace("return 1", "return 3"), ["tests/unit/test_kinds.py", "tests/unit/test_marked.py"]),
    (_CONFTEST + "@pytest.fixture\ndef fresh(kinds): return kinds\n", ["tests/unit/test_fresh.py"]),
    (_CONFTEST.replace("_always(): pass", "_always(): return 1"), ["tests/unit"]),
    (_CONFTEST + "X = 1\n", ["tests/unit"]),
    (_CONFTEST + "def pytest_configure(config): pass\n", ["tests/unit"]),
    (_CONFTEST.replace("_always():", "_always(kinds):").replace("return 1", "return 3"), ["tests/unit"]),
])
def test_a_conftest_change_is_narrowed_only_when_named_fixtures_changed(tmp_path, after, selected):
    _make(tmp_path, {"tests/unit/conftest.py": after, "tests/unit/test_kinds.py": "def test_x(kinds): pass\n",
                     "tests/unit/test_marked.py": "import pytest\npytestmark = pytest.mark.usefixtures('kinds')\n",
                     "tests/unit/test_fresh.py": "def test_x(fresh): pass\n", "tests/unit/test_other.py": "def test_x(): pass\n"})
    result = _select(tmp_path, ["tests/unit/conftest.py"], base_conftests={"tests/unit/conftest.py": _CONFTEST})
    assert result.selected == selected


def test_renamed_re_exports_are_followed(tmp_path):
    _make(tmp_path, {"sherpa/store/__init__.py": "from .usage import rounds as _rounds\nfrom . import stats as _stats\nusage_stats = _stats.usage_stats\n",
                     "sherpa/store/usage.py": "", "sherpa/store/stats.py": "",
                     "tests/unit/test_one.py": "from sherpa import store\nstore._rounds()\n", "tests/unit/test_two.py": "from sherpa import store\nstore.usage_stats()\n"})
    assert _select(tmp_path, ["sherpa/store/usage.py"]).selected == ["tests/unit/test_one.py"]
    assert _select(tmp_path, ["sherpa/store/stats.py"]).selected == ["tests/unit/test_two.py"]


def test_other_worktrees_inside_the_tree_are_not_read(tmp_path):
    _make(tmp_path, {"VERSION": "", "tests/unit/test_version.py": _ROOT_LINE + 'V = ROOT / "VERSION"\n',
                     ".claude/worktrees/agent-1/.git": "gitdir: x\n", ".claude/worktrees/agent-1/VERSION": ""})
    assert _select(tmp_path, ["VERSION"]).selected == ["tests/unit/test_version.py"]


def test_a_test_that_scans_the_folder_is_added_but_does_not_count_as_an_own_test(tmp_path):
    scan = _ROOT_LINE + 'SRC = ROOT / "sherpa"\ndef test_x():\n    for p in sorted(SRC.rglob("*.py")):\n        pass\n'
    _make(tmp_path, {"sherpa/deep/new.py": "", "sherpa/worlds.py": "", "sherpa/data.json": "{}",
                     "tests/contract/test_gate.py": scan, "tests/unit/test_worlds.py": ""})
    assert _select(tmp_path, ["sherpa/worlds.py"]).selected == ["tests/contract/test_gate.py", "tests/unit/test_worlds.py"]
    assert _select(tmp_path, ["sherpa/deep/new.py"]).escalated
    assert "tests/contract/test_gate.py" not in _select(tmp_path, ["sherpa/data.json"]).related


def test_a_name_written_in_comments_or_docstrings_is_not_a_use(tmp_path):
    _make(tmp_path, {"scripts/tool.sh": "", "tests/unit/test_a.py": '"""scripts/tool.sh の話。"""\n# scripts/tool.sh\n',
                     "scripts/other.sh": "# scripts/tool.sh と対\n"})
    assert RefIndex(tmp_path).users_of("scripts/tool.sh") == set()
    assert _select(tmp_path, ["scripts/tool.sh"]).escalated


def test_a_helper_used_by_the_root_conftest_widens_and_other_helpers_do_not(tmp_path):
    _make(tmp_path, {"tests/conftest.py": "import _shared\n", "tests/_shared.py": "", "tests/_loop.py": "",
                     "tests/api/conftest.py": "import _suite\n", "tests/_suite.py": "", "tests/api/test_a_api.py": "",
                     "tests/_outer.py": "import _loop\n", "tests/unit/test_loop.py": "from _outer import x\n",
                     "tests/unit/test_other.py": "", "tests/contract/test_c.py": ""})
    shared = _select(tmp_path, ["tests/_shared.py"])
    assert shared.escalated and shared.not_slow_dirs == []
    assert _select(tmp_path, ["tests/_loop.py"]).selected == ["tests/unit/test_loop.py"]
    assert _select(tmp_path, ["tests/_suite.py"]).selected == ["tests/api"]


def test_a_product_file_used_by_a_conftest_runs_at_least_one_test_of_that_suite(tmp_path):
    _make(tmp_path, {"sherpa/worlds.py": "", "tests/unit/test_worlds.py": "", "tests/api/conftest.py": "from sherpa import worlds\n",
                     "tests/api/test_a_api.py": "", "tests/api/test_b_api.py": ""})
    assert _select(tmp_path, ["sherpa/worlds.py"]).selected == ["tests/api/test_a_api.py", "tests/unit/test_worlds.py"]


def test_goldens_select_the_tests_that_read_them_through_the_tool(tmp_path):
    _make(tmp_path, {"tests/unit/goldens/render/a.json": "{}", "tests/unit/goldens/lost.json": "{}", "tests/unit/test_other.py": "",
                     "scripts/golden/render_golden.py": 'from pathlib import Path\nROOT = Path(__file__).resolve().parents[2]\n'
                                                 'DIR = ROOT / "tests" / "unit" / "goldens" / "render"\n',
                     "tests/unit/test_render_golden.py": "from scripts.golden import render_golden\n"})
    assert _select(tmp_path, ["tests/unit/goldens/render/a.json"]).selected == ["tests/unit/test_render_golden.py"]
    assert _select(tmp_path, ["tests/unit/goldens/lost.json"]).selected == ["tests/unit"]


def test_markdown_that_the_product_or_tests_read_is_not_treated_as_a_document(tmp_path):
    _make(tmp_path, {"sherpa/skills_base/trace/SKILL.md": "", "fixtures/corpus/case/a.md": "", "docs/a.md": "",
                     "tests/unit/test_docs_gates.py": "", "tests/unit/test_skills.py": 'DIR = "sherpa/skills_base/trace"\n',
                     "tests/unit/test_corpus.py": _ROOT_LINE + 'C = ROOT / "fixtures" / "corpus"\n'})
    gate = "tests/unit/test_docs_gates.py"
    assert _select(tmp_path, ["docs/a.md"]).selected == [gate]
    assert _select(tmp_path, ["sherpa/skills_base/trace/SKILL.md"]).selected == [gate, "tests/unit/test_skills.py"]
    assert _select(tmp_path, ["fixtures/corpus/case/a.md"]).selected == ["tests/unit/test_corpus.py", gate]
    assert _select(tmp_path, ["sherpa/lonely/SKILL.md"]).escalated


def test_uses_through_an_entrance_that_re_exports_the_name_are_followed(tmp_path):
    _make(tmp_path, {"sherpa/store/__init__.py": "from .db import init_schema\nfrom .users import get_user\n",
                     "sherpa/store/db.py": "from . import schema_accounts\n", "sherpa/store/schema_accounts.py": "", "sherpa/store/users.py": "",
                     "tests/unit/test_retired.py": "from sherpa import store\nstore.init_schema()\n",
                     "tests/unit/test_patched.py": "from sherpa import store\ndef test_x(monkeypatch):\n    monkeypatch.setattr(store, 'get_user', None)\n"})
    assert _select(tmp_path, ["sherpa/store/db.py"]).selected == ["tests/unit/test_retired.py"]
    assert _select(tmp_path, ["sherpa/store/schema_accounts.py"]).selected == ["tests/unit/test_retired.py"]
    assert _select(tmp_path, ["sherpa/store/users.py"]).selected == ["tests/unit/test_patched.py"]


def test_a_test_that_borrows_helpers_from_a_selected_test_is_selected(tmp_path):
    _make(tmp_path, {"sherpa/reader.py": "", "tests/unit/test_reader.py": "from sherpa import reader\ndef _make(): pass\n",
                     "tests/unit/test_reader_slow.py": "from test_reader import _make\n"})
    assert _select(tmp_path, ["sherpa/reader.py"]).selected == ["tests/unit/test_reader.py", "tests/unit/test_reader_slow.py"]


def test_a_router_brings_the_tests_that_call_its_urls_or_the_whole_api_suite(tmp_path):
    _make(tmp_path, {"sherpa/routers/files.py": '@router.get("/files/{fid}/download")\ndef f(fid): pass\n', "sherpa/routers/quiet.py": "",
                     "tests/unit/test_files.py": "", "tests/unit/test_quiet.py": "", "tests/contract/test_c.py": "",
                     "tests/unit/test_api_surface.py": "", "tests/unit/test_app_route_order.py": "",
                     "tests/api/test_authz_matrix.py": 'ROWS = [("GET", "/files/1/download")]\n', "tests/api/test_far.py": 'U = "/other"\n',
                     "tests/e2e/test_mocked_ui.py": 'U = "/files/1"\n'})
    always = ["tests/unit/test_api_surface.py", "tests/unit/test_app_route_order.py"]
    assert _select(tmp_path, ["sherpa/routers/files.py"]).selected == [
        "tests/api/test_authz_matrix.py", "tests/contract", always[0], always[1], "tests/unit/test_files.py"]
    assert _select(tmp_path, ["sherpa/routers/quiet.py"]).selected == ["tests/api", "tests/contract", *always, "tests/unit/test_quiet.py"]


def test_a_router_part_outside_the_routers_folder_and_the_modules_it_uses_bring_the_url_tests(tmp_path):
    _make(tmp_path, {"sherpa/ext/common.py": 'router = APIRouter(prefix="/ext/v1")\n', "sherpa/opener.py": "",
                     "sherpa/ext/jobs.py": 'from sherpa.ext.common import router\nfrom sherpa import opener\n@router.post("/jobs")\ndef f(): pass\n',
                     "tests/unit/test_opener.py": "", "tests/unit/test_api_surface.py": "", "tests/contract/test_c.py": "",
                     "tests/api/test_jobs.py": 'U = "/ext/v1/jobs"\n', "tests/api/test_other.py": 'U = "/ext/v1/search"\n'})
    assert _select(tmp_path, ["sherpa/ext/jobs.py"]).selected == ["tests/api/test_jobs.py", "tests/contract", "tests/unit/test_api_surface.py"]
    result = _select(tmp_path, ["sherpa/opener.py"])
    assert result.selected == ["tests/api/test_jobs.py", "tests/unit/test_opener.py"] and "api" in result.areas


def test_a_shell_part_brings_the_tests_of_the_scripts_that_source_it(tmp_path):
    _make(tmp_path, {"scripts/lib/run-common.sh": "", "scripts/check.sh": ". scripts/lib/run-common.sh\n",
                     "tests/unit/test_run_common.py": 'S = "scripts/lib/run-common.sh"\n', "tests/contract/test_check.py": 'S = "scripts/check.sh"\n'})
    assert _select(tmp_path, ["scripts/lib/run-common.sh"]).selected == ["tests/contract/test_check.py", "tests/unit/test_run_common.py"]
    _make(tmp_path, {"scripts/timeline.py": "", "scripts/trace.py": "import timeline\n", "tests/unit/test_timeline.py": "from scripts import timeline\n",
                     "tests/unit/test_trace.py": "from scripts import trace\n"})
    assert _select(tmp_path, ["scripts/timeline.py"]).selected == ["tests/unit/test_timeline.py", "tests/unit/test_trace.py"]


def test_the_slow_mark_inside_a_string_is_not_a_slow_test(tmp_path):
    _make(tmp_path, {"tests/unit/test_text.py": 'T = "import pytest\\n@pytest.mark.slow\\ndef test_x(): pass"\n',
                     "tests/unit/test_real.py": "import pytest\npytestmark = [pytest.mark.slow]\n"})
    assert "slow" not in _select(tmp_path, ["tests/unit/test_text.py"]).areas
    assert "slow" in _select(tmp_path, ["tests/unit/test_real.py"]).areas


def test_downloaded_programs_are_not_read(tmp_path):
    _make(tmp_path, {"VERSION": "", "tools/codex/run.sh": "cat VERSION\n", ".venv-ocr/x.py": "V = 'VERSION'\n", "tools/own.sh": "cat VERSION\n"})
    assert RefIndex(tmp_path).users_of("VERSION") == {"tools/own.sh"}


def test_web_files_always_bring_browser_tests(tmp_path):
    _make(tmp_path, {"web/usage.html": '<script src="usage-trends.js"></script>', "web/usage-trends.js": "", "web/alone.js": "",
                     "tests/e2e/test_stats_ui.py": 'URL = "/usage.html"\n', "tests/e2e/test_other_ui.py": "",
                     "tests/unit/test_web_assets.py": 'X = "web/usage-trends.js"\n'})
    assert _select(tmp_path, ["web/usage-trends.js"]).selected == ["tests/e2e/test_stats_ui.py", "tests/unit/test_web_assets.py"]
    assert _select(tmp_path, ["web/alone.js"]).selected == ["tests/e2e"]


def test_a_use_only_from_a_conftest_is_not_an_own_test(tmp_path):
    _make(tmp_path, {"sherpa/worlds.py": "", "tests/api/conftest.py": "from sherpa import worlds\n", "tests/api/test_a_api.py": ""})
    assert _select(tmp_path, ["sherpa/worlds.py"]).escalated


def test_deleting_tests_alone_still_runs_something(tmp_path):
    _make(tmp_path, {"tests/unit/test_other.py": ""})
    result = _select(tmp_path, [], deleted_test_files=["tests/unit/test_gone.py"])
    assert result.escalated and result.selected


def test_removed_files_do_not_widen_unless_something_still_points_to_them(tmp_path):
    _make(tmp_path, {"sherpa/keep.py": "", "tests/unit/test_keep.py": "", "tests/unit/test_stale.py": "from sherpa import old_used\n",
                     "sherpa/reader.py": 'PATH = "sherpa/old_read.py"\n'})
    gone = ["sherpa/old.py", "sherpa/old_used.py"]
    result = _select(tmp_path, ["sherpa/keep.py", *gone], removed_files=gone)
    assert result.selected == ["tests/unit/test_keep.py", "tests/unit/test_stale.py"] and not result.escalated
    assert _select(tmp_path, ["sherpa/keep.py", "sherpa/old_read.py"], removed_files=["sherpa/old_read.py"]).escalated


def test_a_new_unused_fixture_does_not_widen_but_a_changed_one_does(tmp_path):
    _make(tmp_path, {"sherpa/keep.py": "", "tests/unit/test_keep.py": "", "tests/fixtures/probe/plan.json": "{}"})
    changed = ["sherpa/keep.py", "tests/fixtures/probe/plan.json"]
    assert _select(tmp_path, changed, added_files=changed[1:]).selected == ["tests/unit/test_keep.py"]
    assert _select(tmp_path, changed).escalated
    assert _select(tmp_path, changed[1:], added_files=changed[1:]).escalated      # 選んだ試験が 0 件のままでは終わらせない


def test_modules_loaded_by_name_are_followed(tmp_path):
    _make(tmp_path, {"tests/unit/_cases_a.py": "", "tests/unit/_runner.py": "import importlib\nT = {'a': '_cases_a'}\n"
                     "def load(k):\n    return importlib.import_module(T[k])\n",
                     "tests/unit/test_cases.py": "import _runner\n", "tests/unit/test_other.py": ""})
    assert _select(tmp_path, ["tests/unit/_cases_a.py"]).selected == ["tests/unit/test_cases.py"]


def test_a_common_file_name_alone_does_not_point_to_a_file(tmp_path):
    _make(tmp_path, {"scripts/bench/README.md": "", "eval/README.md": "", "tests/unit/test_docs_gates.py": "",
                     "tests/unit/test_words.py": 'NAMES = ["README.md"]\n', "tests/unit/test_exact.py": 'P = "scripts/bench/README.md"\n'})
    assert _select(tmp_path, ["scripts/bench/README.md"]).selected == ["tests/unit/test_docs_gates.py", "tests/unit/test_exact.py"]


def test_setting_definitions_widen_without_unrelated_slow_tests(tmp_path):
    slow = "import pytest\nfrom sherpa.store import settings\n@pytest.mark.slow\ndef test_x(): pass\n"
    _make(tmp_path, {"sherpa/store/settings.py": "", "tests/unit/test_settings_slow.py": slow,
                     "tests/unit/test_far_slow.py": slow.replace("from sherpa.store import settings\n", ""), "tests/contract/test_c.py": ""})
    result = _select(tmp_path, ["sherpa/store/settings.py"])
    assert result.escalated and result.not_slow_dirs == ["tests/contract", "tests/unit"]
    tails = [c[3:] for c in plan_pytest_commands(result.selected, result.not_slow_dirs, ["tests/unit/test_settings_slow.py"])]
    assert tails == [["tests/unit", "-m", "not slow", "-q"], ["tests/unit/test_settings_slow.py", "-m", "slow", "-q"],
                     ["tests/contract", "-m", "not slow", "-q"]]


@pytest.mark.parametrize("changed", ["pyproject.toml", "requirements.txt", "constraints.txt", "tests/conftest.py", "scripts/ci/gate_slice.py"])
def test_changes_that_can_reach_any_test_run_everything_including_slow(changed, repo_refs):
    result = _select(REPO, [changed], refs=repo_refs)
    assert result.escalated and {"tests/unit", "tests/contract"} <= set(result.selected) and result.not_slow_dirs == []


@pytest.mark.parametrize("changed", ["sherpa/auth.py", "sherpa/front_auth.py", "sherpa/deps.py", "sherpa/safe_open.py", "sherpa/path_rules.py",
                                     "sherpa/scope.py", "sherpa/scope_sel.py", "sherpa/ingest/text_kind.py"])
def test_the_foundations_of_access_control_always_run_the_whole_api_suite(changed, repo_refs):
    """認証・権限・秘匿・範囲の土台は、固有の試験があっても API の試験を全件流す。一覧のファイルが消えたら気づく。"""
    assert (REPO / changed).is_file()
    assert {"tests/api", "tests/contract"} <= set(_select(REPO, [changed], refs=repo_refs).selected)


@pytest.mark.parametrize("changed,must", [
    ("sherpa/ext/codex_jobs.py", {"tests/api/test_ext_codex_jobs.py", "tests/api/test_ext_codex_jobs_worker.py", "tests/unit/test_api_surface.py"}),
    ("sherpa/routers/documents.py", {"tests/api/test_authz_matrix.py", "tests/api/test_download_unledgered.py", "tests/unit/test_app_route_order.py"}),
    ("sherpa/redact_keys.py", {"tests/unit/test_read_key_block_redact.py", "tests/unit/test_compare_documents_redact.py",
                               "tests/unit/test_read_tools_golden.py", "tests/unit/test_personal_file_tools.py"}),
    ("sherpa/providers/codex/sandbox.py", {"tests/unit/test_retired_cloud_provider_no_send.py"}),
    ("sherpa/model_catalog.py", {"tests/unit/test_retired_cloud_provider_no_send.py", "tests/unit/test_public_settings_snapshot.py",
                                 "tests/unit/test_default_agent_autoselect.py", "tests/unit/test_openai_seed_blocked_guard.py"}),
    ("sherpa/ext/middleware.py", {"tests/api/test_authz_matrix.py", "tests/api/test_ext_codex_jobs.py"}),
    ("sherpa/store/schema_accounts.py", {"tests/unit/test_schema_retired_columns.py", "tests/unit/test_store_surface.py"}),
    ("sherpa/parts/read/kb_tools/text_read.py", {"tests/unit/test_agentic_search_slow.py"}),
    ("scripts/lib/run-common.sh", {"tests/contract/test_check_production_auth_mode.py", "tests/contract/test_check_production_openai_base_url.py"}),
    ("sherpa/auth.py", {"tests/contract/test_ssrf_allowlist.py", "tests/unit/test_docs_gates.py"}),
    ("sherpa/graph_fit.py", {"tests/unit/test_graph_tools.py"}),
    ("docs/manual/90-リファレンス.md", {"tests/unit/test_docs_gates.py"}),
    ("VERSION", {"tests/unit/test_package_install.py"}),
    ("scripts/bench/answer_eval.py", {"tests/unit/test_answer_eval.py", "tests/unit/test_answer_eval_integrity.py"}),
])
def test_known_files_of_this_repository_keep_their_tests(changed, must, repo_refs):
    """この木の実物で、逆引きが効いていること（外部送信の許可リスト・環境変数の文書化は `sherpa/` の変更で必ず流れる）。"""
    result = _select(REPO, [changed], refs=repo_refs)
    whole = tuple(s + "/" for s in result.selected if not s.endswith(".py"))
    assert not result.escalated and {t for t in must if t not in result.selected and not t.startswith(whole)} == set()
