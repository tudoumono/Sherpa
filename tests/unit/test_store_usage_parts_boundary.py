"""部品 `sherpa.store.usage_agg` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib

import pytest

from sherpa.store import usage_agg

_DIR = pathlib.Path(usage_agg.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


def test_siblings_are_imported_as_modules_only():
    """部品の中のモジュールどうしは `from . import <モジュール>` で引く（値で import すると、差し替える場所が 2 つに分かれる）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                assert node.module is None and all(a.name in _MODULES for a in node.names), f"{path.name}:{node.lineno}"


def test_connection_is_imported_only_in_base():
    """`_connect`・`_ensure` を `sherpa.store.db` から引くのは `base` だけ（読み手は `base._connect()` の形で読む）。"""
    for path in sorted(_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "db":
                assert path.stem == "base", f"{path.name}:{node.lineno}"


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
    assert len(homes) == 83
    loaded = {m: importlib.import_module(f"sherpa.store.usage_agg.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_connect_patch_reaches_the_readers_in_summary_and_quality(monkeypatch):
    """`usage_stats`（`summary`）と、その中で呼ぶ `depth_quality_stats`（`quality`）が開く接続は、置き場所（`base`）への差し替えを読む。"""
    from sherpa.store.usage_agg import base, quality, summary

    for module in (summary, quality):
        assert "base._connect()" in pathlib.Path(module.__file__).read_text(encoding="utf-8")
    fake = object()
    monkeypatch.setattr(base, "_connect", fake)
    assert summary.base._connect is fake and quality.base._connect is fake


def test_cache_write_patch_reaches_the_reader_in_conv_sql(monkeypatch):
    """`conv_sql` がキャッシュ書き込みの欄を作る関数は、置き場所（`vocab`）への差し替えを読む。"""
    from sherpa.store.usage_agg import conv_sql, vocab

    source = pathlib.Path(conv_sql.__file__).read_text(encoding="utf-8")
    assert "vocab._cache_write_fields" in source
    fake = object()
    monkeypatch.setattr(vocab, "_cache_write_fields", fake)
    assert conv_sql.vocab._cache_write_fields is fake


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所（`base`）の接続への差し替えが、部品の外の読み手（`sherpa.store` が出す集計）に届く。"""
    from sherpa import store
    from sherpa.store.usage_agg import base

    class _Opened(Exception):
        pass

    def _open():
        raise _Opened
    monkeypatch.setattr(base, "_ensure", lambda: None)
    monkeypatch.setattr(base, "_connect", _open)
    for call in (lambda: store.usage_stats(days=1), lambda: store.depth_quality_stats(days=1)):
        with pytest.raises(_Opened):
            call()
