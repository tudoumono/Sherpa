"""`scripts/refactor/shim_check.py`（旧の入口の付け替えが名前の読み替えだけかを AST で確かめる道具）の契約テスト。一時の git リポジトリで確かめる。"""
from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.refactor import shim_check, shim_rewrite

_FILES = {
    "scripts/ci/arch_rules.toml": 'scan = ["pkg"]\nshims = ["pkg.old"]\n',
    "pkg/__init__.py": "",
    "pkg/module_entrance.py": "",
    "pkg/parts/__init__.py": "",
    "pkg/parts/base.py": "LIMIT = 1\ndef helper():\n    return 'real'\n",
    "pkg/parts/search.py": "from . import base\ndef search():\n    return base.helper()\n",
    "pkg/side.py": "def side():\n    return 'side'\n",
    "pkg/old.py": ('from . import side\nfrom .module_entrance import install as _install_entrance\n\n'
                   '_install_entrance(__name__, "pkg.parts", {"helper": "base", "LIMIT": "base", "search": "search"})\n'
                   'del _install_entrance\n'),
    "pkg/user.py": ("import json\nfrom pkg import old\nfrom pkg.old import search\n\n"
                    "def run():\n    return json.dumps([old.helper(), search(), old.LIMIT + 1, old.side.side(), {'stage': 'old'}])\n"),
    "tests/test_x.py": ('from pkg import old\n\ndef test_a(monkeypatch):\n    monkeypatch.setattr(old, "helper", lambda: 1)\n'
                        '    monkeypatch.setattr("pkg.old.LIMIT", 2)\n'),
}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


def _repo(root: Path) -> None:
    for rel, text in _FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    assert shim_rewrite.main(["--root", str(root), "--paths", "pkg", "tests", "--entrance", "pkg.old"]) == 0


def _check(root: Path) -> int:
    return shim_check.main(["--root", str(root), "--base", "HEAD", "--entrance", "pkg.old", "--paths", "pkg", "tests"])


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    p = root / rel
    text = p.read_text(encoding="utf-8")
    assert old in text
    p.write_text(text.replace(old, new), encoding="utf-8")


def test_rename_only_passes_even_when_the_entrance_is_deleted(tmp_path, capsys):
    _repo(tmp_path)
    assert "base.helper()" in (tmp_path / "pkg/user.py").read_text()
    assert _check(tmp_path) == 0
    assert "比べたファイル 2 件・問題 0 件" in capsys.readouterr().out
    (tmp_path / "pkg/old.py").unlink()
    assert _check(tmp_path) == 0


def test_any_other_difference_is_listed(tmp_path, capsys):
    _repo(tmp_path)
    _edit(tmp_path, "pkg/user.py", "base.LIMIT + 1", "base.LIMIT + 2")
    _edit(tmp_path, "pkg/user.py", "'stage': 'old'", "'stage': 'parts'")
    _edit(tmp_path, "pkg/user.py", "import json\n", "import json, os\n")
    _edit(tmp_path, "tests/test_x.py", '"pkg.parts.base.LIMIT"', '"pkg.parts.search.LIMIT"')
    (tmp_path / "pkg/new.py").write_text("x = 1\n", encoding="utf-8")
    assert _check(tmp_path) == 1
    out = capsys.readouterr().out
    assert "NG: pkg/user.py: 読み替え以外の違い（基点 5 行目〜・今 5 行目〜）" in out
    assert "NG: pkg/user.py: 置き場所以外の import が増えた: os" in out
    assert "NG: tests/test_x.py: 読み替え以外の違い（基点 3 行目〜・今 3 行目〜）" in out
    assert "NG: pkg/new.py: 変更の種類 A" in out
    assert "比べたファイル 2 件・問題 4 件" in out


def test_canon_follows_the_table_and_nested_entrances(tmp_path):
    t1 = shim_rewrite.Table("pkg.outer", modules={"old": "pkg.old"})
    t2 = shim_rewrite.Table("pkg.old", owners={"helper": ("pkg.parts.base", "helper")}, modules={"side": "pkg.side"},
                            reexport=False)
    assert shim_check.canon("pkg.outer.old.helper", [t1, t2]) == "pkg.parts.base.helper"
    assert shim_check.canon("pkg.old.side.side", [t1, t2]) == "pkg.side.side"
    assert shim_check.canon("pkg.old.unknown", [t1, t2]) == "pkg.old.unknown"


def test_data_strings_are_compared_as_they_are(tmp_path):
    _repo(tmp_path)
    table = shim_rewrite.build_table(tmp_path, "pkg.old", _FILES["pkg/old.py"], rel="pkg/old.py")
    before = 'X = {"stage": "pkg.old.helper"}\nmock.patch("pkg.old.helper")\n'
    assert shim_check.compare_file(tmp_path, "pkg/zz.py", before,
                                   'X = {"stage": "pkg.parts.base.helper"}\nmock.patch("pkg.old.helper")\n', [table]) == [
        "pkg/zz.py: 読み替え以外の違い（基点 1 行目〜・今 1 行目〜）"]
    assert shim_check.compare_file(tmp_path, "pkg/zz.py", before,
                                   'X = {"stage": "pkg.old.helper"}\nmock.patch("pkg.parts.base.helper")\n', [table]) == []


def test_imports_moved_out_of_a_function_are_listed(tmp_path, capsys):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/lazy.py").write_text("def f():\n    from pkg import old\n    return old.helper()\n", encoding="utf-8")
    _repo(tmp_path)
    assert (tmp_path / "pkg/lazy.py").read_text() == "def f():\n    from pkg.parts import base\n    return base.helper()\n"
    assert _check(tmp_path) == 0
    (tmp_path / "pkg/lazy.py").write_text("from pkg.parts import base\n\n\ndef f():\n    return base.helper()\n", encoding="utf-8")
    assert _check(tmp_path) == 1
    out = capsys.readouterr().out
    assert "NG: pkg/lazy.py: 置き場所以外の import が増えた: pkg.parts.base" in out
    assert "比べたファイル 3 件・問題 1 件" in out
