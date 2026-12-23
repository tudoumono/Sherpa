"""プラグインの配置先とストアの利用設定を同じ控えから戻す。"""
from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from pathlib import Path

import pytest

from _backup_docker import _STORE_FILES, _store_archive
from sherpa import chat_extensions, plugin_directory
from _backup_support import BACKUP, RESTORE, ROOT, _make_backup_dir, _named_env, _run, _untouched

pytestmark = pytest.mark.contract


def _environment(tmp_path):
    env, log = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env.update(YES="1", REPLACE="sherpa-wftest")
    return env, log


@pytest.mark.slow
def test_restore_definitions_and_switches(tmp_path, monkeypatch):
    env, log = _environment(tmp_path)
    source = tmp_path.resolve() / "source plugins"
    shutil.copytree(ROOT / "examples/chat-extensions", source)
    env.pop("SHERPA_CHAT_EXTENSIONS_DIR")
    with Path(env["SHERPA_ENV_FILE"]).open("a") as f:
        f.write(f'SHERPA_CHAT_EXTENSIONS_DIR="{source}"\n')
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS_DIR", str(source))
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS", "brief")
    before = chat_extensions.catalog(active=[], discover=True)
    assert set(before) == {"brief", "export-notes"}
    settings = {plugin_directory.SETTING: {"brief": False, "export-notes": True}}
    monkeypatch.setitem(_STORE_FILES["pg"], "base/1/123", json.dumps(settings).encode())
    _store_archive(Path(f"{log}.pg.tar.gz"), "pg")
    r = _run([str(BACKUP)], env)
    assert r.returncode == 0, r.stderr
    folder, = (tmp_path / "bk").iterdir()
    target = tmp_path.resolve() / "plugins"
    shutil.copytree(source / "brief", target / "brief")
    (target / "brief/prompt.md").write_text("keep")
    pg = tmp_path / "restored-settings"
    env.update(SHERPA_CHAT_EXTENSIONS_DIR=str(target), FAKE_PG_RESTORE=str(pg))
    r = _run([str(RESTORE), str(folder)], env)
    assert r.returncode == 0, r.stdout + r.stderr
    saved, = tmp_path.glob("plugins.before-restore-*")
    assert (saved / "brief/prompt.md").read_text() == "keep"
    monkeypatch.setenv("SHERPA_CHAT_EXTENSIONS_DIR", str(target))
    assert plugin_directory.discover() == sorted(before)
    assert chat_extensions.catalog(active=[], discover=True) == before
    restored = json.loads(pg.read_bytes())
    assert restored == settings
    active = plugin_directory.enabled(restored[plugin_directory.SETTING])
    assert chat_extensions.catalog(active=active) == {"export-notes": before["export-notes"]}


@pytest.mark.slow
def test_backup_skips_unused_files_and_requires_identifiable_restore_target(tmp_path):
    env, _ = _environment(tmp_path)
    target = Path(env["SHERPA_CHAT_EXTENSIONS_DIR"])
    shutil.copytree(ROOT / "examples/chat-extensions/brief", target / "brief")
    extras = ["draft", "memo.txt", "brief/old", "brief.bak", "brief/notes.txt", "author"]
    for name in extras:
        item = target / name
        if name.endswith(".txt"):
            item.write_text("keep")
        else:
            item.mkdir()
            (item / "notes.txt").write_text("keep")
    (target / "author/manifest.json").write_text("{}")
    result = _run([str(BACKUP)], env)
    assert result.returncode == 0, result.stderr
    assert all(name in result.stderr for name in extras)
    folder, = (tmp_path / "bk").iterdir()
    assert (folder / "volumes/sherpa-wftest_pg.tar.gz").is_file()
    with tarfile.open(folder / "users.tar.gz") as archive:
        assert any(Path(name).name == "u1.txt" for name in archive.getnames())
    with tarfile.open(folder / "chat-extensions.tar.gz") as archive:
        assert {item.name for item in archive if item.isfile()} == {"brief/manifest.json", "brief/prompt.md"}

    manifest = target / "brief/manifest.json"
    original = manifest.read_bytes()
    manifest.unlink()
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode != 0 and "プラグイン専用" in result.stderr
    assert not list(tmp_path.glob("plugins.before-restore-*"))
    manifest.write_bytes(original)
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode == 0, result.stderr
    saved, = tmp_path.glob("plugins.before-restore-*")
    assert all((saved / name).exists() and not (target / name).exists() for name in extras)
    assert (saved / "brief/old/notes.txt").read_text() == "keep"
    assert (target / "brief/manifest.json").is_file()


@pytest.mark.slow
@pytest.mark.parametrize("same_path", [True, False])
def test_metadata_only_backup_does_not_authorize_unrelated_restore(tmp_path, same_path):
    env, _ = _environment(tmp_path)
    source = Path(env["SHERPA_CHAT_EXTENSIONS_DIR"])
    source.mkdir()
    (source / "README.md").write_text("keep")
    (source / ".DS_Store").touch()
    result = _run([str(BACKUP)], env)
    assert result.returncode == 0, result.stderr
    folder, = (tmp_path / "bk").iterdir()
    target = source if same_path else tmp_path / "other"
    (target / "reports").mkdir(parents=True)
    (target / "reports/schema.json").write_text("keep")
    (target / "reports/manifest.json").write_text('{"name":"site"}')
    (target / "index.html").write_text("keep")
    env["SHERPA_CHAT_EXTENSIONS_DIR"] = str(target)
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode != 0 and "プラグイン専用" in result.stderr
    assert (target / "reports/schema.json").read_text() == "keep"


@pytest.mark.parametrize("name", ["../outside", "link", "brief/prompt.md"])
def test_invalid_plugin_archive_stops_before_restore(tmp_path, name):
    env, log = _environment(tmp_path)
    folder = _make_backup_dir(tmp_path, False)
    archive = folder / "chat-extensions.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        member = tarfile.TarInfo(name)
        if name == "link":
            member.type = tarfile.SYMTYPE
            member.linkname = "brief"
        tf.addfile(member)
    with (folder / "MANIFEST").open("a") as f:
        f.write(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
    r = _run([str(RESTORE), str(folder)], env)
    assert r.returncode != 0 and "検査に失敗" in r.stderr
    _untouched(tmp_path, log)


@pytest.mark.slow
def test_old_backup_keeps_current_plugins(tmp_path):
    env, _ = _environment(tmp_path)
    target = Path(env["SHERPA_CHAT_EXTENSIONS_DIR"])
    target.mkdir()
    (target / "original").write_text("keep")
    r = _run([str(RESTORE), str(_make_backup_dir(tmp_path, False))], env)
    assert r.returncode == 0, r.stderr
    assert (target / "original").read_text() == "keep"


@pytest.mark.parametrize("case", ["other", "parent-link", "linked-folder", "linked-file", "overlap"])
def test_wrong_plugin_place_stops_backup(tmp_path, case):
    env, log = _environment(tmp_path)
    target = Path(env["SHERPA_CHAT_EXTENSIONS_DIR"])
    if case == "other":
        target.mkdir()
        (target / "documents").mkdir()
        (target / "documents/schema.json").write_text("keep")
        (target / "README.md").write_text("keep")
    elif case == "parent-link":
        target.symlink_to(tmp_path, target_is_directory=True)
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = str(target / "child")
    elif case == "linked-folder":
        target.mkdir()
        (target / "brief").symlink_to(ROOT / "examples/chat-extensions/brief")
    elif case == "linked-file":
        (target / "brief").mkdir(parents=True)
        (target / "brief/manifest.json").symlink_to(tmp_path / "users/u1.txt")
    else:
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = str(tmp_path.resolve() / "users/child")
    r = _run([str(BACKUP)], env)
    assert r.returncode != 0 and "プラグイン" in r.stderr
    assert not (tmp_path / "bk").exists()
    _untouched(tmp_path, log)


@pytest.mark.parametrize("case", ["kb", "double-slash", "case", "legacy", "legacy-case"])
def test_plugin_restore_overlap_before_writes(tmp_path, case):
    env, log = _environment(tmp_path)
    folder = _make_backup_dir(tmp_path, False)
    if not case.startswith("legacy"):
        archive = folder / "chat-extensions.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(ROOT / "examples/chat-extensions/brief", "brief")
        with (folder / "MANIFEST").open("a") as f:
            f.write(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
    if case == "kb":
        env["SHERPA_KB_DIR"] = str(tmp_path.resolve() / "library")
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = env["SHERPA_KB_DIR"] + "/world/plugins"
    elif case in {"case", "legacy-case"}:
        env["SHERPA_USERS_DIR"] = str(tmp_path.resolve() / "new-users")
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = str(tmp_path.resolve() / "New-users")
    elif case == "double-slash":
        env["SHERPA_USERS_DIR"] = str(tmp_path.resolve() / "new-users")
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = "/" + env["SHERPA_USERS_DIR"]
    else:
        env["SHERPA_CHAT_EXTENSIONS_DIR"] = env["SHERPA_USERS_DIR"]
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode != 0 and "重なっています" in result.stderr
    _untouched(tmp_path, log)


@pytest.mark.slow
def test_default_plugin_directory_round_trip(tmp_path):
    env, _ = _environment(tmp_path)
    env.pop("SHERPA_CHAT_EXTENSIONS_DIR")
    app = tmp_path.resolve() / "app"
    shutil.copytree(ROOT / "scripts/lib", app / "scripts/lib")
    for script in (BACKUP, RESTORE):
        shutil.copy2(script, app / "scripts")
    plugins = app / "chat-extensions"
    shutil.copytree(ROOT / "examples/chat-extensions/brief", plugins / "brief")
    result = _run([str(app / "scripts/backup.sh")], env)
    assert result.returncode == 0, result.stderr
    folder, = (tmp_path / "bk").iterdir()
    plugins.rename(app / "saved")
    result = _run([str(app / "scripts/restore.sh"), str(folder)], env)
    assert result.returncode == 0, result.stderr
    assert (plugins / "brief/prompt.md").read_bytes() == (app / "saved/brief/prompt.md").read_bytes()


@pytest.mark.slow
def test_absent_plugins_do_not_activate_destination_definitions(tmp_path):
    env, _ = _environment(tmp_path)
    target = Path(env["SHERPA_CHAT_EXTENSIONS_DIR"])
    assert not target.exists()
    result = _run([str(BACKUP)], env)
    assert result.returncode == 0, result.stderr
    folder, = (tmp_path / "bk").iterdir()
    shutil.copytree(ROOT / "examples/chat-extensions/brief", target / "brief")
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode == 0, result.stderr
    assert not list(target.iterdir())
    saved, = tmp_path.glob("plugins.before-restore-*")
    assert (saved / "brief/manifest.json").is_file()
