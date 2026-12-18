"""置き場を変えた後の個人ファイルの削除と期限切れの掃除: 実物を「今の置き場＋利用者＋rel_path」で探す。
台帳の絶対パスが旧の置き場を指していても、今の置き場の実物が消え、旧の置き場の同じ名前は残る。リンク・置き場の外・区切りや `..` は断る。
偽物は DB（store）だけ。
"""
from __future__ import annotations

import contextlib

import pytest

from sherpa import runtime_deps, store
from sherpa.routers import workspace
from sherpa.startup import common, maintenance

UID = "u-alpha"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    old, new = tmp_path / "old-users", tmp_path / "new-users"
    for base in (old, new):
        (base / UID / "workspace" / "files").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    monkeypatch.setattr(runtime_deps, "_USERS_DIR", new)
    monkeypatch.setattr(common, "_USERS_DIR", new)
    monkeypatch.setattr(store, "audit", lambda *a, **k: None)
    monkeypatch.setattr(store, "workspace_file_lock", lambda uid, rel: contextlib.nullcontext())
    monkeypatch.setattr(store, "no_live_upload_for_path", lambda uid, rel: True)
    return tmp_path, old / UID / "workspace" / "files", new / UID / "workspace" / "files"


def _row(rel, old_files):
    return {"id": 1, "user_id": UID, "rel_path": rel, "original_path": str(old_files / rel)}


def _delete(monkeypatch, row) -> dict:
    monkeypatch.setattr(workspace, "_current_user", lambda request: {"uid": UID})
    monkeypatch.setattr(store, "delete_workspace_file", lambda uid, fid: row)
    return workspace.workspace_file_delete(1, request=None)


def _sweep(monkeypatch, row) -> dict:
    monkeypatch.setattr(store, "expired_workspace_files", lambda: [row])
    monkeypatch.setattr(store, "claim_workspace_file_expired", lambda fid: {"id": fid})
    return maintenance._sweep_expired_workspace()


def test_delete_removes_the_file_in_the_current_place(dirs, monkeypatch):
    _tmp, old, new = dirs
    (old / "a.txt").write_text("old")
    (new / "a.txt").write_text("new")
    assert _delete(monkeypatch, _row("a.txt", old))["physical_deleted"] is True
    assert not (new / "a.txt").exists() and (old / "a.txt").read_text() == "old"


def test_sweep_removes_the_file_in_the_current_place(dirs, monkeypatch):
    _tmp, old, new = dirs
    (old / "a.txt").write_text("old")
    (new / "a.txt").write_text("new")
    assert _sweep(monkeypatch, _row("a.txt", old)) == {"deleted": 1, "failed": 0}
    assert not (new / "a.txt").exists() and (old / "a.txt").read_text() == "old"


@pytest.mark.parametrize("rel", ["../a.txt", "sub/a.txt", "..", "", "a\\b.txt"])
def test_unsafe_rel_path_is_refused(dirs, monkeypatch, rel):
    _tmp, old, new = dirs
    (new.parent / "a.txt").write_text("x")
    (new / "sub").mkdir()
    (new / "sub" / "a.txt").write_text("x")
    assert _delete(monkeypatch, _row(rel, old))["physical_deleted"] is False
    assert _sweep(monkeypatch, _row(rel, old)) == {"deleted": 0, "failed": 1}
    assert (new.parent / "a.txt").exists() and (new / "sub" / "a.txt").exists()


def test_link_to_outside_is_refused(dirs, monkeypatch):
    tmp, old, new = dirs
    target = tmp / "outside" / "t.txt"
    target.write_text("t")
    (new / "l.txt").symlink_to(target)
    assert _delete(monkeypatch, _row("l.txt", old))["physical_deleted"] is False
    assert _sweep(monkeypatch, _row("l.txt", old)) == {"deleted": 0, "failed": 1}
    assert target.read_text() == "t"


def test_orphan_sweep_keeps_files_whose_name_was_decomposed_by_a_backup(tmp_path, monkeypatch):
    """Mac で控えを戻すと、濁点のある名前の形（NFC → NFD）が変わる。台帳にあるファイルを、台帳に無いものとして消さない。"""
    import contextlib
    import unicodedata

    from sherpa import store
    from sherpa.startup import common, maintenance
    files = tmp_path / "u1" / "workspace" / "files"
    files.mkdir(parents=True)
    kept, orphan = "調べたいこと.txt", "台帳に無いファイル.txt"
    (files / unicodedata.normalize("NFD", kept)).write_text("利用者のメモ", encoding="utf-8")
    (files / orphan).write_text("x", encoding="utf-8")
    monkeypatch.setattr(common, "_USERS_DIR", tmp_path)
    monkeypatch.setattr(store, "get_user", lambda uid: {"uid": uid, "status": "active"})
    monkeypatch.setattr(store, "live_workspace_rel_paths", lambda uid: {kept})
    monkeypatch.setattr(store, "no_live_upload_for_path", lambda uid, rel: rel != kept)
    monkeypatch.setattr(store, "workspace_file_lock", lambda uid, rel: contextlib.nullcontext())
    assert maintenance._gc_orphan_workspace_files() == {"deleted": 1, "failed": 0}
    assert [unicodedata.normalize("NFC", p.name) for p in files.iterdir()] == [kept]


def test_orphan_sweep_rechecks_the_name_on_disk_inside_the_lock(tmp_path, monkeypatch):
    """台帳の一覧を取った後に、分けた形の名前で成果物が登録されたら、片付けは錠の中の確かめ直しで残す。"""
    import contextlib
    import unicodedata

    from sherpa import store
    from sherpa.startup import common, maintenance
    files = tmp_path / "u1" / "workspace" / "files"
    files.mkdir(parents=True)
    name = unicodedata.normalize("NFD", "ガイド.txt")
    (files / name).write_text("成果物", encoding="utf-8")
    locked = []

    @contextlib.contextmanager
    def lock(uid, rel):
        locked.append(rel)
        yield

    monkeypatch.setattr(common, "_USERS_DIR", tmp_path)
    monkeypatch.setattr(store, "get_user", lambda uid: {"uid": uid, "status": "active"})
    monkeypatch.setattr(store, "live_workspace_rel_paths", lambda uid: set())
    monkeypatch.setattr(store, "no_live_upload_for_path", lambda uid, rel: rel != name)
    monkeypatch.setattr(store, "workspace_file_lock", lock)
    assert maintenance._gc_orphan_workspace_files() == {"deleted": 0, "failed": 0}
    assert [p.name for p in files.iterdir()] == [name]
    assert locked == sorted({name, unicodedata.normalize("NFC", name)})
