"""`scripts/ci/gate_run.py`（ゲートの実行・記録・引き継ぎ）の契約テスト。一時の git リポジトリで、本物の pytest を流す。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from scripts.ci import gate_run

REPO = Path(__file__).resolve().parents[2]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


def _commit(root: Path, message: str, **files: str) -> str:
    for rel, text in files.items():
        _write(root, rel, text)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def base_repo(tmp_path_factory):
    """`sherpa/a.py`・`sherpa/b.py` と、その試験がある木。`main` から枝を切った所（試験ごとに写して使う）。"""
    root = tmp_path_factory.mktemp("gate") / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    with (root / ".git" / "config").open("a", encoding="utf-8") as f:
        f.write("[user]\n\temail = t@example.com\n\tname = T\n[commit]\n\tgpgsign = false\n")
    _commit(root, "base", **{".gitignore": "tmp/\n__pycache__/\n.pytest_cache/\n", "sherpa/a.py": "X = 1\n", "sherpa/b.py": "X = 1\n",
                             "tests/unit/test_a.py": "from sherpa import a\n\ndef test_a():\n    assert a.X\n",
                             "tests/unit/test_b.py": "from sherpa import b\n\ndef test_b():\n    assert b.X == 1\n"})
    _git(root, "checkout", "-qb", "work")
    return root


@pytest.fixture
def repo(base_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(gate_run, "_LOCK_DIR", tmp_path / "locks")
    return Path(shutil.copytree(base_repo, tmp_path / "repo"))


def _gate(root: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    import os
    full = {**os.environ, "SHERPA_GATE_LOCK_DIR": str(root.parent / "locks"), "PYTHONPATH": str(root), **(env or {})}
    return subprocess.run([sys.executable, str(REPO / "scripts" / "ci/gate_slice.py"), "--base", "main", *args],
                          cwd=root, env=full, capture_output=True, text=True, timeout=120)


def _result_line(text: str) -> str:
    return next(line.strip() for line in text.splitlines() if "ゲートの結果: " in line)


@pytest.mark.slow
def test_since_runs_only_what_changed_and_what_failed_and_records_no_values(repo):
    first = _commit(repo, "両方を変える", **{"sherpa/a.py": "X = 2\n", "sherpa/b.py": "X = 2\n"})
    red = _gate(repo, env={"SHERPA_SECRET_FOR_TEST": "do-not-store-me"})
    assert red.returncode == 1 and "落ちたファイル tests/unit/test_b.py" in red.stdout
    assert "do-not-store-me" not in (repo / "tmp/gate/runs.jsonl").read_text(encoding="utf-8")

    # 環境が違えば引き継がない
    refused = _gate(repo, "--since", first, "--dry-run")
    assert "引き継げない" in refused.stdout and "環境変数が前の回と違います" in refused.stdout

    # 落ちた試験は、変更と関係が無くても流し直す。通った試験は省く
    env = {"SHERPA_SECRET_FOR_TEST": "do-not-store-me"}
    _commit(repo, "試験の期待値を直す", **{"README.md": "x\n", "tests/unit/test_docs_gates.py": "def test_d():\n    pass\n"})
    plan = _gate(repo, "--since", first, "--dry-run", env=env)
    command = next(line for line in plan.stdout.splitlines() if " -m pytest " in line)
    assert "test_b.py" in command and "test_docs_gates.py" in command and "test_a.py" not in command
    assert _gate(repo, "--since", first, env=env).returncode == 1       # 直っていないので赤のまま

    _commit(repo, "直す", **{"sherpa/b.py": "X = 1\n"})
    rest = _gate(repo, "--since", first, env=env)
    assert rest.returncode == 0
    shown = _gate(repo, "--since", first, "--dry-run", env=env).stdout       # 続きの回は、同じ SINCE で確かめる
    assert "検収に使える結果: あり" in shown and _result_line(rest.stdout) == _result_line(shown)
    assert "検収に使える結果: なし" in _gate(repo, "--dry-run", env=env).stdout
    whole = _gate(repo, env={**env, "PYTEST_ADDOPTS": "-k no_such_test"})    # 外からの指定で絞っても、全部が流れる
    assert whole.returncode == 0 and "・0 件" not in _result_line(whole.stdout)


def _record(root: Path, items, **kw) -> gate_run.RunRecord:
    record = gate_run.new_record(root, "main", set(items))
    for key, value in {"returncode": 0, **kw}.items():
        setattr(record, key, value)
    return record


_UNIT, _API = ("tests/unit/test_a.py", "fast"), ("tests/api/test_x_api.py", "fast")


def test_results_of_suites_that_use_outside_services_are_never_carried_over(repo):
    sha = _commit(repo, "変更", **{"sherpa/a.py": "X = 3\n"})
    gate_run.save_run(repo, _record(repo, [_UNIT, _API]))
    rest, refused = gate_run.items_after(repo, sha, _record(repo, [_UNIT, _API]), set())
    assert (rest, refused) == ({_API}, "")
    rest, _ = gate_run.items_after(repo, sha, _record(repo, [_UNIT, _API]), {_UNIT})
    assert rest == {_UNIT, _API}


@pytest.mark.parametrize("change,reason", [
    (dict(dirty="abc"), "記録がありません"), (dict(returncode=2), "記録がありません"), (dict(returncode=-1), "記録がありません"),
    (dict(since="x"), "記録がありません"), (dict(merge_base="0" * 40), "基点"), (dict(environment="other"), "環境変数"),
    (dict(started=0.0), "24 時間"), (dict(returncode=1, failed_files=["(結果なし)"]), "特定できません"),
    (dict(returncode=1), "特定できません"), (dict(failed_files=["(結果なし)"]), "特定できません"),
    (dict(skipped=1, skipped_files=["(不明)"]), "特定できません"), (dict(skipped=1), "特定できません"),
])
def test_a_run_that_is_not_the_same_kind_is_not_carried_over(repo, change, reason):
    sha = _commit(repo, "変更", **{"sherpa/a.py": "X = 3\n"})
    gate_run.save_run(repo, _record(repo, [_UNIT], **change))
    rest, refused = gate_run.items_after(repo, sha, _record(repo, [_UNIT]), set())
    assert rest == {_UNIT} and reason in refused


def test_files_that_skipped_or_failed_are_run_again(repo):
    sha = _commit(repo, "変更", **{"sherpa/a.py": "X = 3\n"})
    other, third = ("tests/unit/test_b.py", "fast"), ("tests/unit/test_c.py", "fast")
    gate_run.save_run(repo, _record(repo, [_UNIT, other, third], returncode=1, failed_files=[other[0]], skipped=1, skipped_files=[_UNIT[0]]))
    rest, refused = gate_run.items_after(repo, sha, _record(repo, [_UNIT, other, third]), set())
    assert (rest, refused) == ({_UNIT, other}, "")


def test_old_records_are_dropped(repo):
    for i in range(3):
        gate_run.save_run(repo, _record(repo, [_UNIT], started=float(i)))
    gate_run.save_run(repo, _record(repo, [_UNIT]))
    assert len(gate_run.load_runs(repo)) == 1


@pytest.mark.parametrize("change,why", [
    ({}, ""),
    ({"head": "0" * 40}, "コミットが違います"), ({"dirty": "x"}, "未コミット"), ({"moved": True}, "変わりました"),
    ({"merge_base": "0" * 40}, "基点が違います"), ({"environment": "x"}, "環境変数が違います"), ({"items": []}, "流していない試験"),
    ({"returncode": 1}, "成功していません"), ({"returncode": -1}, "成功していません"), ({"started": 1.0}, "24 時間"),
    ({"parts": [gate_run.Part("api", 0, 3, 1, 1.0, outages=1)]}, "停止で飛ばした試験が 1 件"),
])
def test_a_result_is_reused_for_acceptance_only_under_the_same_conditions(repo, change, why):
    (repo / "tmp/gate").mkdir(parents=True)
    old = _record(repo, [_UNIT])
    for name, value in change.items():
        setattr(old, name, value)
    (repo / "tmp/gate/runs.jsonl").write_text(json.dumps(asdict(old)) + "\n", encoding="utf-8")
    found, reason = gate_run.reusable_run(repo, _record(repo, [_UNIT]))
    assert (found is None, why in reason) == (bool(why), True)


def test_a_failure_on_this_commit_is_not_dropped_by_since(repo):
    other = ("tests/unit/test_b.py", "fast")
    first = _git(repo, "rev-parse", "HEAD")
    gate_run.save_run(repo, _record(repo, [_UNIT]))
    _commit(repo, "次", **{"sherpa/b.py": "X = 3\n"})
    gate_run.save_run(repo, _record(repo, [_UNIT, other], returncode=1, failed_files=[_UNIT[0]]))
    rest, refused = gate_run.items_after(repo, first, _record(repo, [_UNIT, other]), {other})
    assert (rest, refused) == ({_UNIT, other}, "")
    gate_run.save_run(repo, _record(repo, [_UNIT, other], returncode=2, failed_files=["(結果なし)"]))
    assert "特定できません" in gate_run.items_after(repo, first, _record(repo, [_UNIT, other]), {other})[1]


def test_a_past_result_is_not_written_into_the_log_of_a_new_run(repo):
    past = (_record(repo, [_UNIT]), "")
    assert "ゲートの結果" in "".join(gate_run.reuse_lines({_UNIT}, past, True))
    assert "ゲートの結果" not in "".join(gate_run.reuse_lines({_UNIT}, past, False))


def test_the_environment_is_the_settings_the_tests_read_but_not_who_ran_it(monkeypatch):
    before = gate_run.environment_hash()
    monkeypatch.setenv("CODEX_THREAD_ID", "another-session")
    monkeypatch.setenv("CODEX_SESSION_ID", "another-session")
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "another-call")
    assert gate_run.environment_hash() == before
    for name in ("SHERPA_ANY_SETTING", "DATABASE_URL", "PGPORT", "NEO4J_URI", "ES_URL", "PATH", "PLAYWRIGHT_BROWSERS_PATH"):
        with monkeypatch.context() as m:
            m.setenv(name, "changed")
            assert gate_run.environment_hash() != before, name


def test_untracked_file_hash_uses_bounded_reads(repo, monkeypatch):
    large = repo / "sample.bin"
    large.write_bytes(b"x" * (1024 * 1024 + 1))
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("一括読み込み"))
    before = gate_run.dirty_hash(repo)
    with large.open("ab") as stream:
        stream.write(b"y")
    assert before and before != gate_run.dirty_hash(repo)


def test_a_later_failure_or_edit_does_not_borrow_the_wrong_result(repo):
    assert "記録がありません" in gate_run.reusable_run(repo, _record(repo, [_UNIT]))[1]
    gate_run.save_run(repo, _record(repo, [_UNIT]))
    gate_run.save_run(repo, _record(repo, [_UNIT, _API], returncode=1))
    assert "成功していません" in gate_run.reusable_run(repo, _record(repo, [_UNIT]))[1]
    gate_run.save_run(repo, _record(repo, [_UNIT]))
    assert gate_run.reusable_run(repo, _record(repo, [_UNIT]))[0]
    _write(repo, "tests/unit/new_helper.py", "A = 1\n")
    one = gate_run.dirty_hash(repo)
    _write(repo, "tests/unit/new_helper.py", "A = 2\n")
    assert one and gate_run.dirty_hash(repo) != one
    assert "未コミット" in gate_run.reusable_run(repo, _record(repo, [_UNIT]))[1]


def test_a_tree_changed_during_the_run_is_recorded(repo):
    edits = "import pathlib\ndef test_a(): pathlib.Path('left_behind.py').write_text('')\n"
    _write(repo, "tests/unit/test_a.py", edits)
    _git(repo, "commit", "-qam", "x")
    cmd = [sys.executable, "-m", "pytest", "tests/unit/test_a.py", "-q", "-p", "no:cacheprovider"]
    record = gate_run.run(repo, [cmd], _record(repo, [_UNIT]))
    assert (record.returncode, record.moved) == (0, True) and "検収に使えません" in gate_run.result_line(record, 0)


def test_the_same_worktree_cannot_run_two_gates_and_others_are_shown(repo, tmp_path):
    with gate_run.hold_worktree(repo):
        with pytest.raises(gate_run.AlreadyRunning, match=str(repo)):
            gate_run.hold_worktree(repo)
        assert any(str(repo) in who for who in gate_run.others_running())
        with gate_run.hold_worktree(tmp_path / "another"):
            pass
    assert gate_run.others_running() == []


def test_a_command_that_leaves_no_report_is_not_a_success(repo):
    ok = [sys.executable, "-m", "pytest", "tests/unit/test_a.py", "-q"]
    silent = [sys.executable, "-c", "pass"]     # 終了コード 0 だが、結果の XML を書かない
    record = gate_run.run(repo, [ok, silent], _record(repo, [_UNIT]))
    assert record.returncode == 2 and record.failed_files == ["(結果なし)"]
    nothing = [sys.executable, "-c", "raise SystemExit(5)", "-m", "slow"]   # 0 件の終了コードでも、XML が無ければ何をしたか分からない
    assert gate_run.run(repo, [ok, nothing], _record(repo, [_UNIT])).returncode == 2


@pytest.mark.parametrize("reason,outage", [
    ("DB down: connection failed", True), ("infra down", True), ("ES 未起動", True), ("PG 未起動", True), ("DB 未接続: x", True), ("ES unavailable", True),
    ("PostgreSQL に接続できない: x", True), ("PostgreSQL に届かない", True), ("Postgres/Neo4j 未接続: x", True), ("DB down（Postgres 未起動）", True),
    ("Chromium for Playwright is not installed: x", True),
    ("大文字小文字を区別するファイルシステムが必要", False), ("閉域キットを作るスクリプトは Linux 専用", False), ("symlink unavailable", False),
    ("この環境には marp CLI（tools/marp）が導入されていない", False), ("could not import 'tiktoken'", False), ("psql も docker も無い", False),
    ("破壊的な DB 統合テスト（SHERPA_AUDIT_CHAIN_DB_TEST=1 で明示有効化）", False),
])
def test_skips_caused_by_an_outage_are_told_apart(repo, tmp_path, reason, outage):
    report = tmp_path / "r.xml"
    report.write_text('<testsuite><testcase classname="tests.unit.test_a" name="t" time="0"><skipped type="pytest.skip" message='
                      f'{quoteattr(reason)}>x</skipped></testcase></testsuite>', encoding="utf-8")
    assert gate_run._read_junit(report, repo)[:3] == (1, 1, int(outage))


def test_syntax_errors_stop_before_running(repo):
    _write(repo, "sherpa/a.py", "def broken(:\n")
    stop, _notes = gate_run.preflight(repo, ["sherpa/a.py"], set())
    assert stop == ["構文エラー: sherpa/a.py:1"]


def test_estimate_adds_up_only_the_parts_that_run():
    durations = {"tests/unit/test_a.py": {"fast": 2.0, "slow": 30.0}, "tests/unit/test_b.py": {"fast": 1.0}}
    total, slowest, unknown = gate_run.estimate({("tests/unit/test_a.py", "fast"), ("tests/unit/test_b.py", "fast"),
                                                 ("tests/unit/test_new.py", "fast")}, durations)
    assert (total, slowest[0], unknown) == (3.0, (2.0, "tests/unit/test_a.py"), 1)


def test_durations_are_rebuilt_from_reports(repo, tmp_path):
    report = tmp_path / "r.xml"
    report.write_text('<testsuites><testsuite><testcase classname="tests.unit.test_a" name="t" time="1.5"/>'
                      '<testcase classname="tests.unit.test_a.TestK" name="u" time="0.5"/></testsuite></testsuites>')
    (repo / "scripts/ci").mkdir(parents=True)
    assert gate_run.write_durations(repo, [f"fast={report}", f"slow={report}"]) == 1
    body = json.loads((repo / gate_run.DURATIONS).read_text(encoding="utf-8"))
    assert body["files"] == {"tests/unit/test_a.py": {"fast": 2.0, "slow": 2.0}}
    assert gate_run.load_durations(repo) == body["files"]
