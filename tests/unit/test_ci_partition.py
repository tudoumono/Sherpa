"""公開CIでも通常試験の重複・漏れを許さない。"""
from pathlib import Path
from types import SimpleNamespace


from scripts.ci_partition import pytest_collection_modifyitems


def test_parallel_parts_cover_each_file_once():
    root = Path(__file__).resolve().parents[2]
    paths = [p for group in ("unit", "contract") for p in (root / "tests" / group).rglob("test_*.py")]
    expected = [SimpleNamespace(path=path) for path in paths]
    parts = []
    for number in (0, 1):
        config = SimpleNamespace(rootpath=root, getoption=lambda _, n=number: n,
                                 hook=SimpleNamespace(pytest_deselected=lambda items: None))
        items = expected.copy()
        pytest_collection_modifyitems(config, items)
        parts.append({item.path for item in items})
    assert all(parts)
    assert not parts[0] & parts[1]
    assert parts[0] | parts[1] == set(paths)
