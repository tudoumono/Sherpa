"""`scripts/refactor/patch_audit.py`（試験の差し替えが効いているかの記録と、前後の両方向の比べ）の契約テスト。"""
from __future__ import annotations

import json
import sys
import types
from unittest import mock

import pytest
from _pytest.monkeypatch import MonkeyPatch

from scripts.refactor import patch_audit
from sherpa import module_entrance


@pytest.fixture
def audit(monkeypatch):
    """置き場所 `pa_fake_pkg.owner` と、そこへ回す旧の入口 `pa_fake_entrance` を作り、記録を始める。"""
    pkg, owner, entrance = (types.ModuleType(n) for n in ("pa_fake_pkg", "pa_fake_pkg.owner", "pa_fake_entrance"))
    owner.func = lambda: "real"
    owner.LIMIT = 1
    owner.call = lambda: owner.func()
    other = types.ModuleType("pa_out_of_scope")
    other.func = lambda: "other"
    for m in (pkg, owner, entrance, other):
        monkeypatch.setitem(sys.modules, m.__name__, m)
    module_entrance.install("pa_fake_entrance", "pa_fake_pkg", {"func": "owner", "LIMIT": "owner"})
    records: list[dict] = []
    monkeypatch.setattr(patch_audit, "_PREFIXES", ("pa_fake_entrance", "pa_fake_pkg."))
    monkeypatch.setattr(patch_audit, "_records", records)
    monkeypatch.setattr(patch_audit, "_current", {"test": "t::x"})
    restore = patch_audit.install()
    try:
        yield types.SimpleNamespace(owner=owner, entrance=entrance, other=other, records=records)
    finally:
        restore()


def _rows(records):
    return [(r["via"], r["module"], r["resolved"], r["name"], r["kind"], r["called"]) for r in records]


def test_records_monkeypatch_and_mock_patches_with_resolved_targets(audit):
    owner, entrance = audit.owner, audit.entrance
    mp = MonkeyPatch()
    try:
        mp.setattr(entrance, "func", lambda: "fake")
        assert owner.call() == "fake"
        mp.setattr("pa_fake_entrance.LIMIT", 5)
        assert owner.LIMIT == 5
        mp.setattr(audit.other, "func", lambda: "x")
    finally:
        mp.undo()
    with mock.patch("pa_fake_pkg.owner.func"):
        pass
    with mock.patch("pa_fake_entrance.func", return_value="m") as m:
        assert owner.call() == "m"
        assert m.called
    with mock.patch.object(owner, "func", new=lambda: "given"):
        assert owner.call() == "given"
    with mock.patch.object(owner, "LIMIT", 9):
        assert owner.LIMIT == 9
    with mock.patch.object(audit.other, "func"):
        pass
    assert owner.call() == "real" and owner.LIMIT == 1
    assert _rows(audit.records) == [
        ("monkeypatch", "pa_fake_entrance", "pa_fake_pkg.owner", "func", "func", True),
        ("monkeypatch", "pa_fake_entrance", "pa_fake_pkg.owner", "LIMIT", "other", False),
        ("mock", "pa_fake_pkg.owner", "pa_fake_pkg.owner", "func", "func", False),
        ("mock", "pa_fake_entrance", "pa_fake_pkg.owner", "func", "func", True),
        ("mock", "pa_fake_pkg.owner", "pa_fake_pkg.owner", "func", "func", True),
        ("mock", "pa_fake_pkg.owner", "pa_fake_pkg.owner", "LIMIT", "other", False),
    ]


def test_install_and_restore_put_back_the_original_hooks():
    originals = (MonkeyPatch.setattr, mock._patch.__enter__, mock._patch.__exit__)
    restore = patch_audit.install()
    assert (MonkeyPatch.setattr, mock._patch.__enter__, mock._patch.__exit__) != originals
    restore()
    assert (MonkeyPatch.setattr, mock._patch.__enter__, mock._patch.__exit__) == originals


def _dump(path, rows):
    path.write_text(json.dumps([
        {"test": t, "module": m, "name": n, "kind": k, "called": c, **({"resolved": r} if r else {})}
        for t, m, n, k, c, r in rows]), encoding="utf-8")
    return str(path)


def test_diff_shows_both_directions_and_moved_constants(tmp_path, capsys):
    same = [("t1", "sherpa.es_index", "f", "func", True, "sherpa.es.base"),
            ("t1", "sherpa.es_index", "LIMIT", "other", False, "sherpa.es.base")]
    a = _dump(tmp_path / "a.json", same)
    b = _dump(tmp_path / "b.json", [("t1", "sherpa.es.base", "f", "func", True, None),
                                    ("t1", "sherpa.es.base", "LIMIT", "other", False, None)])
    assert patch_audit.main(["--diff", a, b]) == 0
    out = capsys.readouterr().out
    assert "前→後: 効かなくなった差し替え 0 件・後の記録に無い差し替え 0 件" in out
    assert "後→前: 新しく効くようになった差し替え 0 件・前の記録に無い差し替え 0 件" in out
    assert "差し替えた先が変わった定数 0 件" in out

    before = _dump(tmp_path / "before.json", same + [("t2", "m", "g", "func", True, None),
                                                     ("t3", "m", "gone", "other", False, None)])
    after = _dump(tmp_path / "after.json", [
        ("t1", "sherpa.es.search", "f", "func", True, None),
        ("t1", "sherpa.es.search", "LIMIT", "other", False, None),
        ("t2", "m", "g", "func", False, None),
        ("t4", "m", "h", "func", True, None),
        ("t5", "m", "new", "other", False, None)])
    assert patch_audit.diff(before, after) == 1
    out = capsys.readouterr().out
    assert "NG: 効かなくなった差し替え: g  t2" in out
    assert "NG: 後の記録に無い差し替え: gone  t3" in out
    assert "NG: 新しく効くようになった差し替え: h  t4" in out
    assert "NG: 前の記録に無い差し替え: new  t5" in out
    assert "NG: 差し替えた先が変わった定数: LIMIT  t1  ['sherpa.es.base'] → ['sherpa.es.search']" in out
    assert "前→後: 効かなくなった差し替え 1 件・後の記録に無い差し替え 1 件" in out
    assert "後→前: 新しく効くようになった差し替え 1 件・前の記録に無い差し替え 1 件" in out
    assert "差し替えた先が変わった定数 1 件" in out
