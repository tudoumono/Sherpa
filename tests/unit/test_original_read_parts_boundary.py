"""部品 `sherpa.original_read` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import inspect
import pathlib
import typing

import docx
import openpyxl
import pytest

from sherpa import original_read

_DIR = pathlib.Path(original_read.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")
_ZIP_TOO_BIG = {"error": "大きすぎて開けません（展開サイズ）"}


def _xlsx(path: pathlib.Path, cells: dict[str, str], hidden_row: int | None = None) -> pathlib.Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for ref, value in cells.items():
        ws[ref] = value
    if hidden_row is not None:
        ws.row_dimensions[hidden_row].hidden = True
    wb.save(path)
    return path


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
    """部品の最上位の名前（関数・クラス・代入）は、モジュールごとに重ならず、ほかのモジュールにも束縛されない（import で入る名前も同じ）。"""
    homes: dict[str, str] = {}
    for m in _MODULES:
        for name in _top_level_names(_DIR / f"{m}.py"):
            assert homes.setdefault(name, m) == m, f"{name} が {homes[name]} と {m} の両方にある"
    assert len(homes) == 135
    loaded = {m: importlib.import_module(f"sherpa.original_read.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_state_lives_only_in_base():
    """キャッシュとその鍵・呼び出し元の期限は `base` だけにあり、`call_deadline` が部品の期限に届く。"""
    from sherpa.original_read import base

    for name in ("_cache", "_cache_lock", "_CALL_DEADLINE"):
        assert name in vars(base), name
        for m in _MODULES:
            if m != "base":
                assert name not in vars(importlib.import_module(f"sherpa.original_read.{m}")), f"{name} が {m} にある"
    with base.call_deadline(123.0):
        assert base._CALL_DEADLINE.get() == 123.0
    assert base._CALL_DEADLINE.get() is None


def test_zip_guard_patches_reach_the_readers(tmp_path, monkeypatch):
    """`guard` の `_MAX_ZIP_ENTRIES`・`_zip_actual_size_error` の差し替えが Excel の読み取りの動きを変え、戻すと元に戻る。"""
    from sherpa.original_read import guard, xlsx

    p = _xlsx(tmp_path / "a.xlsx", {"A1": "x"})
    assert "sheets" in xlsx.xlsx_sheets(open(p, "rb"))
    monkeypatch.setattr(guard, "_MAX_ZIP_ENTRIES", 1)
    assert xlsx.xlsx_sheets(open(p, "rb")) == _ZIP_TOO_BIG
    monkeypatch.undo()
    sentinel = {"error": "差し替えた検査"}
    monkeypatch.setattr(guard, "_zip_actual_size_error", lambda f: dict(sentinel))
    assert xlsx.xlsx_sheets(open(p, "rb")) == sentinel
    monkeypatch.undo()
    assert guard._MAX_ZIP_ENTRIES == 10_000
    assert "sheets" in xlsx.xlsx_sheets(open(p, "rb"))


def test_cache_size_patch_reaches_the_loader_in_base(tmp_path, monkeypatch):
    """`base` の `_CACHE_ENTRY_MAX_BYTES` の差し替えが Word の読み取りのキャッシュの動きを変え、戻すと元に戻る。"""
    from sherpa.original_read import base, word

    p = tmp_path / "a.docx"
    docx.Document().save(p)
    before = base._CACHE_ENTRY_MAX_BYTES
    monkeypatch.setattr(base, "_CACHE_ENTRY_MAX_BYTES", 10)
    base._cache.clear()
    word.docx_paragraphs(open(p, "rb"))
    assert not base._cache
    monkeypatch.undo()
    assert base._CACHE_ENTRY_MAX_BYTES == before
    word.docx_paragraphs(open(p, "rb"))
    assert len(base._cache) == 1
    base._cache.clear()


def test_char_cap_patch_reaches_the_reader_in_xlsx(tmp_path, monkeypatch):
    """`xlsx` の `_XLSX_TOTAL_CHARS_MAX` の差し替えが範囲の読み取りの切り詰めを変え、戻すと元に戻る。"""
    from sherpa.original_read import base, xlsx

    p = _xlsx(tmp_path / "big.xlsx", {"A1": "x" * 100, "A2": "y" * 100})
    base._cache.clear()
    monkeypatch.setattr(xlsx, "_XLSX_TOTAL_CHARS_MAX", 150)
    r = xlsx.xlsx_range(open(p, "rb"), "Sheet1", "A1:A2")
    assert r.get("size_clipped") is True and len(r["rows"]) == 1
    monkeypatch.undo()
    r = xlsx.xlsx_range(open(p, "rb"), "Sheet1", "A1:A2")
    assert "size_clipped" not in r and len(r["rows"]) == 2
    base._cache.clear()


def test_layout_chunk_patch_reaches_the_reader_in_xlsx_extras(tmp_path, monkeypatch):
    """`xlsx_extras` の `_LAYOUT_CHUNK_BYTES` の差し替えが非表示の行の読み取りを変え、戻すと元に戻る。"""
    from sherpa.original_read import base, xlsx, xlsx_extras

    p = _xlsx(tmp_path / "l.xlsx", {"A1": "a", "A2": "b", "A3": "c"}, hidden_row=2)
    base._cache.clear()
    assert xlsx.xlsx_range(open(p, "rb"), "Sheet1", "A1:A3")["hidden_rows"] == [2]
    monkeypatch.setattr(xlsx_extras, "_LAYOUT_CHUNK_BYTES", 0)  # 1 回も読めない＝非表示の行を拾えない
    assert "hidden_rows" not in xlsx.xlsx_range(open(p, "rb"), "Sheet1", "A1:A3")
    monkeypatch.undo()
    assert xlsx.xlsx_range(open(p, "rb"), "Sheet1", "A1:A3")["hidden_rows"] == [2]
    base._cache.clear()


def test_type_hints_of_the_parts_resolve_at_runtime():
    """部品の関数・クラスのメソッドの型注釈が、置き場所のモジュールで実行時に解決できる。"""
    checked = 0
    for m in _MODULES:
        module = importlib.import_module(f"sherpa.original_read.{m}")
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


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所（`xlsx`・`base`）への差し替えが、部品の外の読み手（範囲の付け直し・PDF のページ画像の道具）に届く。"""
    import io

    from sherpa.original_read import base, xlsx
    from sherpa.parts.read import xlsx_range
    from sherpa.parts.read.kb_tools import original

    monkeypatch.setattr(xlsx, "xlsx_next_ranges", lambda *a: {"next_range": "patched"})
    r = xlsx_range._xlsx_refresh_next({"range": "A1:B2"}, {"range": "A1:C3"})
    assert r["next_range"] == "patched"
    monkeypatch.setattr(base, "_too_big_fd", lambda f: True)
    assert original._render_pdf_page_image(io.BytesIO(b""), "w", "d", {"page": 1}) == base._SIZE_ERROR
