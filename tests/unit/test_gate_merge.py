"""`scripts/ci/gate_merge.py`（合流のゲート）の契約テスト。一時の git リポジトリで、どこからどこまでを対象にし、いつ検収済みと覚えるかを確かめる。"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.ci import gate_merge, gate_run


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _commit(root: Path, message: str, **files: str) -> str:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


def _lane(root: Path, name: str, **files: str) -> None:
    """統合の枝 `main` から枝を切って 1 回コミットし、`main` へ合流する。"""
    _git(root, "checkout", "-qb", name, "main")
    _commit(root, name, **files)
    _git(root, "checkout", "-q", "main")
    _git(root, "merge", "-q", "--no-ff", "-m", f"merge: {name}", name)


@pytest.fixture(scope="module")
def base_repo(tmp_path_factory):
    root = tmp_path_factory.mktemp("merge") / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[user]\n\temail = t@example.com\n\tname = T\n[commit]\n\tgpgsign = false\n")
    _commit(root, "base", **{
        ".gitignore": "tmp/\n", "sherpa/context.py": "", "sherpa/worlds.py": "from . import context\n", "sherpa/page.py": "", "README.md": "",
        "tests/unit/test_context.py": "from sherpa import context\n", "tests/unit/test_page.py": "from sherpa import page\n",
        "tests/unit/test_docs_gates.py": "", "tests/contract/test_c.py": "", "tests/api/test_page_api.py": "from sherpa import page\n",
        "tests/integration/test_worlds_real.py": "from sherpa import worlds\n", "tests/e2e/test_x_ui.py": ""})
    return root


@pytest.fixture
def repo(base_repo, tmp_path, monkeypatch):
    """試験を流す所だけを偽物にした木。`repo.result` の値が、流した結果になる。"""
    root = Path(shutil.copytree(base_repo, tmp_path / "repo"))
    monkeypatch.chdir(root)
    monkeypatch.setattr(gate_run, "_LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(gate_merge, "_static_checks", lambda _root, _base: True)
    monkeypatch.setattr(gate_run, "missing_services", lambda _suites: [])
    monkeypatch.setattr(gate_merge.shutil, "which", lambda _name: "/bin/ruff")
    state = {"code": 0, "skipped": 0, "ran": [], "during": None}

    def fake_run(_root, commands, record):
        state["ran"] = [gate_run._part_name(c) for c in commands]
        if state["during"]:
            state["during"]()
        record.parts = [gate_run.Part(n, state["code"], 3, state["skipped"], 1.0) for n in state["ran"]]
        record.returncode = state["code"]
        return record
    monkeypatch.setattr(gate_run, "run", fake_run)
    return root, state


_ALL = ["contract+unit（not slow）", "contract+unit（slow）", "api", "integration", "e2e"]


def test_without_a_record_everything_runs_and_then_only_later_changes_are_covered(repo):
    root, state = repo
    assert gate_merge.main([]) == 0 and state["ran"] == _ALL
    first = _git(root, "rev-parse", "HEAD")
    assert gate_merge.verified_commit(root) == first
    _commit(root, "文書", **{"README.md": "x\n"})
    assert gate_merge.main([]) == 0 and state["ran"] == _ALL[:1]


def test_heavy_tests_put_off_in_each_lane_come_back_after_several_merges(repo):
    """枝ごとの検収で外した結合の試験は、後から別の枝が合流しても、合流のゲートの対象に残る。"""
    root, state = repo
    assert gate_merge.main([]) == 0
    _lane(root, "lane-a", **{"sherpa/context.py": "A = 1\n"})      # 結合の試験とは worlds を通した間接の関係
    _lane(root, "lane-b", **{"README.md": "b\n"})
    _lane(root, "lane-c", **{"sherpa/page.py": "C = 1\n"})
    assert gate_merge.main([]) == 0
    assert state["ran"] == ["contract+unit（not slow）", "api", "integration"]


@pytest.mark.parametrize("failure", [{"code": 1}, {"code": 2}, {"skipped": 3}])
def test_a_failed_or_idle_run_is_not_remembered_and_the_next_run_covers_the_same_changes(repo, failure):
    root, state = repo
    assert gate_merge.main([]) == 0
    verified = gate_merge.verified_commit(root)
    _lane(root, "lane-a", **{"sherpa/context.py": "A = 1\n"})
    state.update(failure)
    assert gate_merge.main([]) != 0 and gate_merge.verified_commit(root) == verified
    _lane(root, "fix", **{"README.md": "fix\n"})        # 直しが文書だけでも、前の変更は対象に残る
    state.update(code=0, skipped=0)
    assert gate_merge.main([]) == 0 and "integration" in state["ran"]
    assert gate_merge.verified_commit(root) == _git(root, "rev-parse", "HEAD")


def test_a_run_during_which_the_commit_moved_is_not_remembered(repo):
    root, state = repo
    state["during"] = lambda: _commit(root, "流している間の変更", **{"README.md": "moved\n"})
    assert gate_merge.main([]) != 0 and gate_merge.verified_commit(root) == ""


def test_uncommitted_changes_missing_tools_and_unreachable_services_stop_before_running(repo, monkeypatch):
    root, state = repo
    (root / "new.txt").write_text("x")
    assert gate_merge.main([]) == 4
    (root / "new.txt").unlink()
    monkeypatch.setattr(gate_run, "missing_services", lambda suites: ["Postgres（127.0.0.1:5432）"] if "api" in suites else [])
    assert gate_merge.main([]) == 4 and state["ran"] == [] and gate_merge.verified_commit(root) == ""


def test_an_asked_base_is_never_remembered(repo):
    """検収済みの B で変え、C で A に戻すと、A からの差には出ない。手で指定した始まりの回は、検収済みを進めない。"""
    root, state = repo
    before = _git(root, "rev-parse", "HEAD")
    _commit(root, "画面を変える", **{"sherpa/page.py": "B = 1\n"})
    assert gate_merge.main([]) == 0
    verified = gate_merge.verified_commit(root)
    _commit(root, "元に戻す", **{"sherpa/page.py": ""})
    assert gate_merge.main(["--base", before]) == 0 and gate_merge.verified_commit(root) == verified
    assert gate_merge.main([]) == 0 and "api" in state["ran"]       # 戻した変更も、検収済みのコミットからの差に出る


def test_a_commit_made_while_choosing_tests_is_not_taken_as_verified(repo, monkeypatch):
    root, _state = repo
    choose = gate_merge.make_plan

    def choose_while_merging(*args):
        plan = choose(*args)
        _commit(root, "選んでいる間の合流", **{"sherpa/context.py": "A = 1\n"})
        return plan
    monkeypatch.setattr(gate_merge, "make_plan", choose_while_merging)
    assert gate_merge.main([]) != 0 and gate_merge.verified_commit(root) == ""


def test_outage_skips_and_empty_slow_runs_are_not_remembered(repo, monkeypatch):
    """サービスが途中だけ止まり、一部の試験が飛ばされた回と、印 slow が 0 件だった回。"""
    root, _state = repo
    part = gate_run.Part
    monkeypatch.setattr(gate_run, "Part", lambda n, c, t, s, sec: part(n, c, t, 1, sec, outages=n == "api"))
    assert gate_merge.main([]) != 0 and gate_merge.verified_commit(root) == ""
    monkeypatch.setattr(gate_run, "Part", lambda n, c, t, s, sec: part(n, c, 0 if n.endswith("（slow）") else t, s, sec))
    assert gate_merge.main([]) != 0 and gate_merge.verified_commit(root) == ""


def test_a_record_that_is_not_an_ancestor_is_not_used(repo):
    root, state = repo
    _git(root, "checkout", "-qb", "other")
    _commit(root, "別の線", **{"README.md": "other\n"})
    assert gate_merge.main([]) == 0
    _git(root, "checkout", "-q", "main")
    assert gate_merge.main([]) == 0 and state["ran"] == _ALL


def test_over_the_time_budget_the_result_is_remembered_but_the_gate_is_red(repo, monkeypatch):
    root, _state = repo
    monkeypatch.setattr(gate_merge, "_BUDGET_SEC", 0)
    assert gate_merge.main([]) == 1 and gate_merge.verified_commit(root) == _git(root, "rev-parse", "HEAD")


def test_measurement_ignores_previous_coverage_without_advancing_it(repo):
    root, state = repo
    assert gate_merge.main(["--measure", "serial"]) == 0
    assert state["ran"] == _ALL and not gate_merge.verified_commit(root)
    assert gate_merge.main([]) == 0
    verified = gate_merge.verified_commit(root)
    _commit(root, "文書", **{"README.md": "new\n"})
    assert gate_merge.main(["--measure", "serial"]) == 0
    assert state["ran"] == _ALL and gate_merge.verified_commit(root) == verified
