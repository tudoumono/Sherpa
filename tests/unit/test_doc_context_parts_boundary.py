"""部品 `sherpa.ingest.doc_context` の中の決まりと、置き場所への差し替えが読み手に届くことを確かめる。"""
from __future__ import annotations

import ast
import importlib
import pathlib

from sherpa.ingest import doc_context

_DIR = pathlib.Path(doc_context.__file__).resolve().parent
_MODULES = sorted(p.stem for p in _DIR.glob("*.py") if p.stem != "__init__")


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
    assert len(homes) == 91
    loaded = {m: importlib.import_module(f"sherpa.ingest.doc_context.{m}") for m in _MODULES}
    for name, owner in homes.items():
        others = [m for m, module in loaded.items() if m != owner and name in vars(module)]
        assert not others, f"{name} が {owner} のほかに {others} にも束縛されている"


def test_version_patch_reaches_the_reader_in_storage(monkeypatch):
    """`storage` が保存の鍵に書く版は、置き場所（`core`）への差し替えを読む。"""
    from sherpa.ingest.doc_context import core, storage

    source = pathlib.Path(storage.__file__).read_text(encoding="utf-8")
    assert "core.CONTEXT_IR_SCHEMA_VERSION" in source
    monkeypatch.setattr(core, "CONTEXT_IR_SCHEMA_VERSION", "patched-schema-version")
    assert storage.core.CONTEXT_IR_SCHEMA_VERSION == "patched-schema-version"


def test_candidate_patch_reaches_the_reader_in_record_rows(monkeypatch):
    """`record_rows` が行の識別子を拾うかの判定は、置き場所（`id_mentions`）への差し替えを読む。"""
    from sherpa.ingest.doc_context import id_mentions, record_rows

    source = pathlib.Path(record_rows.__file__).read_text(encoding="utf-8")
    assert "id_mentions.has_identifier_candidate" in source
    fake = object()
    monkeypatch.setattr(id_mentions, "has_identifier_candidate", fake)
    assert record_rows.id_mentions.has_identifier_candidate is fake


def test_owner_patch_reaches_readers_outside_the_part(monkeypatch):
    """置き場所（`core`・`id_mentions`）への差し替えが、部品の外の読み手（派生物の署名・RAG の描画の識別子）に届く。"""
    from sherpa.ingest.derived import sigs
    from sherpa.ingest.doc_context import core, id_mentions
    from sherpa.ingest.rag_render import identifiers

    monkeypatch.setattr(core, "CONTEXT_IR_SCHEMA_VERSION", "patched-schema-version")
    assert "context=patched-schema-version/" in sigs._current_rag_sig()
    monkeypatch.setattr(id_mentions, "has_identifier_candidate", lambda text: False)
    fields = identifiers._extract_identifier_metadata("ABC-123", field_label="項目", evidence_id="e1", locator={})
    assert fields["identifier_mentions"] == [] and fields["identifier_mention_count"] == 0
