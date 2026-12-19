"""部品 `scripts.doctor_parts` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
import shutil
import subprocess
import typing

import pytest

from _fresh_import import run_script

from scripts import doctor_parts

pytestmark = pytest.mark.unit

_DIR = pathlib.Path(doctor_parts.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")
_AZ_KEYED = {"openai_endpoint_kind": "azure", "openai_base_url": "https://x.openai.azure.com/openai/v1",
             "openai_api_key": "sk-real-key"}


def _part(name: str):
    return importlib.import_module(f"scripts.doctor_parts.{name}")


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"
            if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
                assert not any(n.split(".")[0] == "scripts" or n.startswith("doctor_parts") for n in names), \
                    f"{path.name}:{node.lineno}: 部品を上位の名前で読んでいる"


def test_parts_do_not_import_sherpa_at_module_level():
    """部品の先頭では sherpa を import しない（sherpa の読み込みは関数の中だけ）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Import):
                assert not any(a.name.split(".")[0] == "sherpa" for a in node.names), f"{path.name}:{node.lineno}"
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert (node.module or "").split(".")[0] != "sherpa", f"{path.name}:{node.lineno}"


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
    """部品の最上位の名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（import で入る名前も同じ）。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_DIR / f"{m}.py"):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 98
    loaded = {m: _part(m) for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_state_and_sentinel_live_in_one_place():
    """ログの伏せ字の状態は `base`、番人 `_INDETERMINATE` は `consumption` だけにあり、実行が部品の状態を動かす。"""
    homes = {"_log_redaction_lock": "base", "_log_redaction_depth": "base",
             "_log_redaction_captured_original": "base", "_INDETERMINATE": "consumption"}
    for name, home in homes.items():
        assert name in vars(_part(home)), name
        for m in _MODULES:
            if m != home:
                assert name not in vars(_part(m)), f"{name} が {m} にある"
    base = _part("base")
    assert base._log_redaction_depth == 0
    with base._log_redaction_active():
        assert base._log_redaction_depth == 1
    assert base._log_redaction_depth == 0


def test_es_get_patch_reaches_the_reader_in_stores(monkeypatch):
    """`stores` の `_es_get` の差し替えが ES の疎通の結果を変え、戻すと元の関数に戻る。"""
    stores = _part("stores")
    original = stores._es_get
    monkeypatch.setattr(stores, "_es_get", lambda path, timeout=5.0: {"version": {"number": "8.19.20"}})
    assert stores.check_es_connect().status == "ok"

    def _down(path, timeout=5.0):
        raise OSError("down")
    monkeypatch.setattr(stores, "_es_get", _down)
    assert stores._es_get is _down
    assert stores.check_es_connect().status == "ng"
    monkeypatch.undo()
    assert stores._es_get is original


def test_raw_probe_patch_reaches_the_reader_in_codex_checks(monkeypatch):
    """`cloud_probe` の `_run_raw_llm_probe` の差し替えが、`codex_checks` の Codex 認証の実接続の結果を変える。"""
    cloud_probe, codex_checks = _part("cloud_probe"), _part("codex_checks")
    original = cloud_probe._run_raw_llm_probe
    monkeypatch.setattr("sherpa.providers._codex_openai_compat_block_reason", lambda s, **k: None)
    monkeypatch.setattr(cloud_probe, "_run_raw_llm_probe", lambda *a, **k: None)
    r = codex_checks._check_codex_azure_compat(_AZ_KEYED, None, required=True, probe_cloud=True)
    assert (r.status, r.detail) == ("ok", "接続OK")
    monkeypatch.setattr(cloud_probe, "_run_raw_llm_probe", lambda *a, **k: RuntimeError("x"))
    r = codex_checks._check_codex_azure_compat(_AZ_KEYED, None, required=True, probe_cloud=True)
    assert r.status == "ng" and r.detail.startswith("接続に失敗しました")
    monkeypatch.undo()
    assert cloud_probe._run_raw_llm_probe is original


def test_ollama_patches_reach_the_reader_in_ollama_probe(monkeypatch):
    """`ollama_probe` の `_resolve_ollama_usages`・`_probe_ollama_usage` の差し替えが Ollama の確認の結果を変える。"""
    ollama_probe = _part("ollama_probe")
    monkeypatch.setattr(ollama_probe, "_resolve_ollama_usages", lambda s, r: None)
    assert [x.status for x in ollama_probe.check_ollama_probes({}, [])] == ["ng"]
    monkeypatch.setattr(ollama_probe, "_resolve_ollama_usages", lambda s, r: [])
    assert [x.status for x in ollama_probe.check_ollama_probes({}, [])] == ["skip"]
    usage = {"url": "http://localhost:11434", "model": "m", "purposes": ["チャット"]}
    monkeypatch.setattr(ollama_probe, "_resolve_ollama_usages", lambda s, r: [usage])
    monkeypatch.setattr(ollama_probe, "_probe_ollama_usage", lambda url, model, s: (True, "ok"))
    assert [x.status for x in ollama_probe.check_ollama_probes({}, [])] == ["ok"]
    monkeypatch.setattr(ollama_probe, "_probe_ollama_usage", lambda url, model, s: (False, "ng"))
    assert [x.status for x in ollama_probe.check_ollama_probes({}, [])] == ["ng"]


def test_run_all_patch_reaches_main(monkeypatch, capsys):
    """`runner` の `run_all` の差し替えが `main` の出力と終了コードを変える。"""
    runner, base = _part("runner"), _part("base")
    monkeypatch.setattr(runner, "run_all", lambda *, probe_cloud: [base.CheckResult("x", "項目", "ok", "d")])
    assert runner.main() == 0
    assert "合計: OK=1 NG=0 SKIP=0" in capsys.readouterr().out
    monkeypatch.setattr(runner, "run_all", lambda *, probe_cloud: [base.CheckResult("x", "項目", "ng", "d")])
    assert runner.main() == 1


def test_shutil_which_patch_reaches_the_reader_in_codex_checks(monkeypatch):
    """`shutil.which` の差し替えが、`codex_checks` の CLI の有無の判定を変える。"""
    codex_checks = _part("codex_checks")
    class _P:
        returncode = 0
        stdout = "codex-cli 0.144.1\n"
        stderr = ""
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _P())
    for found, status in ((None, "skip"), ("/usr/bin/codex", "ok")):
        monkeypatch.setattr(shutil, "which", lambda name, found=found: found)
        rs = {r.id: r for r in codex_checks.check_codex(None, None, required=False, needs_openai_auth=False,
                                                         note="", probe_cloud=False)}
        assert rs["codex_cli"].status == status


def test_type_hints_of_the_parts_resolve_at_runtime():
    """部品の関数・クラスのメソッドの型注釈が、置き場所のモジュールで実行時に解決できる。"""
    checked = 0
    for m in _MODULES:
        module = _part(m)
        for name, obj in vars(module).items():
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            targets = [(name, obj)] if inspect.isfunction(obj) or inspect.isclass(obj) else []
            if inspect.isclass(obj):
                targets += [(f"{name}.{k}", v) for k, v in vars(obj).items() if inspect.isfunction(v)]
            for label, target in targets:
                try:
                    typing.get_type_hints(target)
                except Exception as e:
                    pytest.fail(f"{m}.{label}: {e!r}")
                checked += 1
    assert checked > 50


def test_running_the_script_calls_main_and_returns_its_exit_code():
    """`scripts/checks/doctor_checks.py` を `__main__` として実行すると、`runner.main` が呼ばれ、その終了コードで終わる（別プロセス・外部へは繋がない）。"""
    out = run_script(
        "import runpy\n"
        "from scripts.doctor_parts import base, runner\n"
        "runner.run_all = lambda *, probe_cloud: [base.CheckResult('x', '項目', 'ng', 'd')]\n"
        "try:\n"
        "    runpy.run_path('scripts/checks/doctor_checks.py', run_name='__main__')\n"
        "except SystemExit as e:\n"
        "    print('exit', e.code)\n")
    assert out.splitlines()[-1] == "exit 1"
    assert "合計: OK=0 NG=1 SKIP=0" in out


def test_owner_patch_reaches_the_reader_in_collect_diagnostics(monkeypatch):
    """置き場所（`runner`）の `run_all` の差し替えが、部品の外の読み手（診断の束の doctor の写し）に届く。"""
    from scripts.checks import collect_diagnostics

    runner, base = _part("runner"), _part("base")
    monkeypatch.setattr(runner, "run_all", lambda *, probe_cloud: [base.CheckResult("x", "項目", "ng", "秘密を含む文")])
    assert collect_diagnostics.build_doctor_snapshot() == [{"id": "x", "label": "項目", "status": "ng"}]


def test_running_the_script_prints_the_same_report_and_exit_code_as_main():
    """`scripts/checks/doctor_checks.py` をパスで実行した標準出力と終了コードは、引数があっても `runner.main()` と同じ（別プロセス・外部へは繋がない）。"""
    out = run_script(
        "import contextlib, io, runpy, sys\n"
        "from scripts.doctor_parts import base, runner\n"
        "runner.run_all = lambda *, probe_cloud: [base.CheckResult('a', '項目A', 'ok', 'x'),\n"
        "                                         base.CheckResult('b', '項目B', 'skip', 'y')]\n"
        "direct = io.StringIO()\n"
        "with contextlib.redirect_stdout(direct):\n"
        "    code = runner.main()\n"
        "sys.argv = ['scripts/checks/doctor_checks.py', '--help']\n"
        "script = io.StringIO()\n"
        "with contextlib.redirect_stdout(script):\n"
        "    try:\n"
        "        runpy.run_path('scripts/checks/doctor_checks.py', run_name='__main__')\n"
        "    except SystemExit as e:\n"
        "        script_code = e.code\n"
        "print(code, script_code, direct.getvalue() == script.getvalue(), 'OK=1' in direct.getvalue())\n")
    assert out.splitlines()[-1] == "0 0 True True"
