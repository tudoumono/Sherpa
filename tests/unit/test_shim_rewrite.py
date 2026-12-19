"""`scripts/refactor/shim_rewrite.py`（旧の入口の import と差し替えを、入口の表の置き場所へ書き換える道具）の契約テスト。一時ディレクトリの実ファイルで確かめる。"""
from __future__ import annotations

from pathlib import Path

from scripts.refactor import shim_rewrite

_OLD = '''"""旧の入口。"""
from . import side
from .parts.base import LIMIT as _LIMIT_COPY
from .module_entrance import install as _install_entrance

_install_entrance(__name__, "pkg.parts", {"helper": "base", "LIMIT": "base", "search": "search", "_req": "search"})
del _install_entrance
'''


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _tree(root: Path, extra: dict[str, str]) -> None:
    _write(root, {
        "scripts/ci/arch_rules.toml": 'scan = ["pkg"]\nshims = ["pkg.old", "pkg.reexp"]\n[components."pkg.parts"]\nallow = []\n',
        "pkg/__init__.py": "",
        "pkg/module_entrance.py": "",
        "pkg/parts/__init__.py": "",
        "pkg/parts/base.py": "LIMIT = 1\ndef helper():\n    return 'real'\n",
        "pkg/parts/search.py": "from . import base\nfrom .base import helper as _req\ndef search():\n    return _req()\n",
        "pkg/side.py": "def side():\n    return 'side'\n",
        "pkg/old.py": _OLD,
        "pkg/reexp.py": "from .parts.base import LIMIT, helper  # noqa: F401\n",
        **extra,
    })


def _run(root: Path, *entrances: str, extra=()) -> int:
    return shim_rewrite.main(["--root", str(root), "--paths", "pkg", "tests",
                              *[a for e in entrances for a in ("--entrance", e)], *extra])


def test_table_is_read_from_the_install_dict_and_the_entrance_bindings(tmp_path):
    _tree(tmp_path, {})
    t = shim_rewrite.build_table(tmp_path, "pkg.old")
    assert not t.reexport
    assert t.owners == {"helper": ("pkg.parts.base", "helper"), "LIMIT": ("pkg.parts.base", "LIMIT"),
                        "search": ("pkg.parts.search", "search"), "_req": ("pkg.parts.search", "_req")}
    assert t.modules == {"side": "pkg.side"}
    assert t.own == {"_LIMIT_COPY"}
    r = shim_rewrite.build_table(tmp_path, "pkg.reexp")
    assert r.reexport and r.owners == {"LIMIT": ("pkg.parts.base", "LIMIT"), "helper": ("pkg.parts.base", "helper")}


def test_rewrites_readers_and_patches_to_the_table_values(tmp_path, capsys):
    _tree(tmp_path, {
        "pkg/user.py": (
            "from pkg import old\n"
            "from pkg.old import search\n"
            "\n"
            "def run():\n"
            "    return old.helper() + search() + str(old.LIMIT) + old.side.side()\n"
            "\n"
            "def later():\n"
            "    from . import old as late\n"
            "    return late.helper()\n"),
        "pkg/multi.py": "from pkg.old import (\n    helper,\n    search,\n)\n\ndef f():\n    return helper() + search()\n",
        "tests/test_x.py": (
            "from unittest import mock\n"
            "from pkg import old\n"
            "import pkg.old as legacy\n"
            "\n"
            "def test_a(monkeypatch):\n"
            '    monkeypatch.setattr(old, "_req", lambda: 1)\n'
            '    monkeypatch.setattr("pkg.old.LIMIT", 2)\n'
            '    with mock.patch("pkg.old.side.side"), mock.patch.object(legacy, "helper"):\n'
            '        assert {"stage": "old"}\n'),
    })
    assert _run(tmp_path, "pkg.old") == 0
    assert (tmp_path / "pkg/user.py").read_text() == (
        "from pkg import side; from pkg.parts import base\n"
        "from pkg.parts import search as parts_search\n"
        "\n"
        "def run():\n"
        "    return base.helper() + parts_search.search() + str(base.LIMIT) + side.side()\n"
        "\n"
        "def later():\n"
        "    from .parts import base\n"
        "    return base.helper()\n")
    assert (tmp_path / "pkg/multi.py").read_text() == (
        "from pkg.parts import base, search as parts_search\n\ndef f():\n    return base.helper() + parts_search.search()\n")
    assert (tmp_path / "tests/test_x.py").read_text() == (
        "from unittest import mock\n"
        "from pkg.parts import search\n"
        "from pkg.parts import base\n"
        "\n"
        "def test_a(monkeypatch):\n"
        '    monkeypatch.setattr(search, "_req", lambda: 1)\n'
        '    monkeypatch.setattr("pkg.parts.base.LIMIT", 2)\n'
        '    with mock.patch("pkg.side.side"), mock.patch.object(base, "helper"):\n'
        '        assert {"stage": "old"}\n')
    assert "止めた所 0 件" in capsys.readouterr().out


def test_dry_run_keeps_files_and_keeps_the_import_line_count(tmp_path, capsys):
    reader = ("from pkg.old import (  # 旧の名前で引く\n    helper,\n)\nfrom pkg import old\n\n"
              "def f():\n    return helper() + old.search() + old.side.side()\n")
    _tree(tmp_path, {"pkg/r.py": reader})
    assert _run(tmp_path, "pkg.old", extra=("--dry-run",)) == 0
    out = capsys.readouterr().out
    assert (tmp_path / "pkg/r.py").read_text() == reader
    assert "+from pkg.parts import base  # 旧の名前で引く" in out
    assert "+from pkg import side; from pkg.parts import search" in out
    assert "書き換えるファイル 1 件・差分 -5 +3 行・止めた所 0 件" in out
    assert "部品の __all__ に出す必要がある下位モジュール: pkg.parts: base" in out


def test_stops_and_lists_what_a_person_must_decide(tmp_path, capsys):
    _tree(tmp_path, {
        "pkg/c.py": "from pkg import old\nfrom pkg.old import _LIMIT_COPY\n\ndef f():\n    return old._LIMIT_COPY, _LIMIT_COPY\n",
        "pkg/facade.py": 'from pkg.old import helper\n__all__ = ["helper"]\n',
        "pkg/a.py": "from pkg.old import helper\n\ndef f():\n    return helper()\n",
        "pkg/value.py": "import importlib\nfrom pkg import old\n\nimportlib.reload(old)\nNAME = 'pkg.old'\n",
        "tests/test_y.py": ('from pkg import a, reexp\n\ndef test(monkeypatch):\n    monkeypatch.setattr(a, "helper", lambda: 1)\n'
                            '    monkeypatch.setattr(reexp, "helper", lambda: 2)\n    assert reexp.LIMIT\n'),
    })
    before = {p: p.read_text() for p in tmp_path.rglob("*.py")}
    assert _run(tmp_path, "pkg.old", "pkg.reexp") == 1
    out = capsys.readouterr().out
    assert {p: p.read_text() for p in tmp_path.rglob("*.py")} == before
    for line in ("pkg/c.py:5: 入口の表に無い名前 _LIMIT_COPY（C）",
                 "pkg/c.py:2: 入口の表に無い名前 _LIMIT_COPY（C）",
                 "pkg/facade.py:1: 取り込んだ名前 helper を出し直している（読み手の名前空間の束縛）",
                 "pkg/a.py:1: 取り込んだ名前 helper を外から pkg.a.helper で読んでいる",
                 "pkg/value.py:4: 入口のモジュールを値として使っている",
                 "pkg/value.py:5: 文字列の中の入口: 'pkg.old'",
                 "tests/test_y.py:5: 入口の helper の差し替え（C）"):
        assert f"止めた所: {line}" in out
    assert "NG 止めた所があるので書かなかった" in out
    assert _run(tmp_path, "pkg.old", "pkg.reexp", extra=("--partial",)) == 1
    assert (tmp_path / "tests/test_y.py").read_text().endswith("    assert base.LIMIT\n")


def test_stops_when_the_reader_binding_of_the_entrance_is_read_from_outside(tmp_path, capsys):
    _tree(tmp_path, {
        "pkg/notify.py": "from pkg import old as legacy\n\ndef f():\n    return legacy.helper()\n",
        "pkg/server.py": "from pkg import old\n\ndef g():\n    return old.helper()\n",
        "pkg/dispatch.py": "from pkg import old as read_old\n\ndef h():\n    return read_old.search()\n",
        "pkg/plain.py": "from pkg import old as quiet\n\ndef k():\n    return quiet.LIMIT\n",
        "tests/test_z.py": ("from pkg import notify, server\nimport pkg as M\n\ndef test(monkeypatch):\n"
                            '    monkeypatch.setattr(notify.legacy, "helper", lambda: 1)\n'
                            '    assert server.old.LIMIT\n'
                            '    M.dispatch.read_old.search()\n'),
    })
    assert _run(tmp_path, "pkg.old", extra=("--dry-run",)) == 1
    out = capsys.readouterr().out
    for line in ("pkg/notify.py:1: 入口の別名 legacy を外から pkg.notify.legacy の形で読んでいる（読み手の名前空間の束縛）",
                 "pkg/server.py:1: 入口の別名 old を外から pkg.server.old の形で読んでいる（読み手の名前空間の束縛）",
                 "pkg/dispatch.py:1: 入口の別名 read_old を外から pkg.dispatch.read_old の形で読んでいる（読み手の名前空間の束縛）"):
        assert f"止めた所: {line}" in out
    assert "書き換えるファイル 4 件・差分 -8 +8 行・止めた所 3 件" in out
    assert "+from pkg.parts import base\n" in out and "+    return base.LIMIT\n" in out


def test_removing_a_whole_import_keeps_the_statements_after_a_semicolon(tmp_path):
    _tree(tmp_path, {
        "pkg/semi.py": ("from pkg.parts import base\nfrom pkg import old; import json\n\n"
                        "def f():\n    return old.helper(), json.dumps(1)\n"),
        "pkg/semi2.py": "import os; from pkg import old\nfrom pkg.parts import base\n\ndef f():\n    return old.helper(), os.sep\n",
    })
    assert _run(tmp_path, "pkg.old") == 0
    assert (tmp_path / "pkg/semi.py").read_text() == (
        "from pkg.parts import base\nimport json\n\ndef f():\n    return base.helper(), json.dumps(1)\n")
    assert (tmp_path / "pkg/semi2.py").read_text() == (
        "import os\nfrom pkg.parts import base\n\ndef f():\n    return base.helper(), os.sep\n")


def test_kept_entrance_binding_still_gets_the_imports_it_needs(tmp_path):
    _tree(tmp_path, {
        "pkg/old.py": "from pkg import side\nfrom pkg.parts.base import helper\n",
        "tests/test_r.py": "from pkg import old, parts\n\ndef f():\n    return old.side.side(), old.unknown, parts\n",
    })
    assert _run(tmp_path, "pkg.old", extra=("--partial",)) == 1
    assert (tmp_path / "tests/test_r.py").read_text() == (
        "from pkg import old, parts; from pkg import side\n\ndef f():\n    return side.side(), old.unknown, parts\n")


def test_stops_when_an_imported_name_is_read_from_outside_through_two_steps(tmp_path, capsys):
    _tree(tmp_path, {
        "pkg/notify.py": "from pkg import old as legacy\n\ndef f():\n    return legacy.helper()\n",
        "pkg/server.py": "from pkg.old import helper\n\ndef g():\n    return helper()\n",
        "pkg/quiet.py": "from pkg.old import LIMIT\n\ndef k():\n    return LIMIT\n",
    })
    cases = {
        "attr": "import pkg.server\n\ndef test():\n    assert pkg.server.helper\n",
        "object": 'import pkg as M\nfrom unittest import mock\n\ndef test():\n    mock.patch.object(M.server, "helper")\n',
        "getattr": 'import pkg as M\n\ndef test():\n    getattr(M.server, "helper")\n',
        "string": 'from unittest import mock\n\ndef test():\n    mock.patch("pkg.notify.legacy.helper")\n',
    }
    for name, text in cases.items():
        (tmp_path / "tests").mkdir(exist_ok=True)
        for p in (tmp_path / "tests").glob("test_*.py"):
            p.unlink()
        (tmp_path / f"tests/test_{name}.py").write_text(text, encoding="utf-8")
        assert _run(tmp_path, "pkg.old", extra=("--dry-run",)) == 1, name
        out = capsys.readouterr().out
        assert "止めた所: pkg/server.py:1: 取り込んだ名前 helper を外から pkg.server.helper で読んでいる" in out, name
        assert "pkg/quiet.py" not in out.split("=== 要約 ===")[1], name
