"""復元時の空き容量・中断時の起動制限と控えの欠落を確認する。"""
from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from _backup_support import (
    BACKUP, COMMON, RESTORE, ROOT, _log, _make_backup_dir, _marker, _named_env, _run, _untouched,
)

pytestmark = pytest.mark.contract

ENTRY_SCRIPTS = ("run-api.sh", "run-answer-worker.sh", "run-ingest-worker.sh", "run-mcp.sh")


def _fake_python(tmp_path: Path) -> str:
    """起動の入口が最後に exec する python の代わり（守りが効かなければ STARTED と出る）。"""
    p = tmp_path / "bin" / "fake-python"
    p.write_text("#!/bin/sh\necho STARTED\n", encoding="utf-8")
    p.chmod(0o755)
    return str(p)


def _host_df(tmp_path: Path, avail_kb: int) -> None:
    """この機械の df の代わり（個人領域・派生物の置き場の空き）。"""
    p = tmp_path / "bin" / "df"
    p.write_text("#!/bin/sh\nprintf 'Filesystem 1024-blocks Used Available Capacity Mounted\\n"
                 f"/dev/fakehost 99999999 0 {avail_kb} 0%% /\\n'\n", encoding="utf-8")
    p.chmod(0o755)


def test_restore_stops_before_removing_when_docker_space_is_short(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False, extra=("unpacked_kb_pg=4000000",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_DF_AVAIL_KB": "1000000"})
    assert r.returncode == 1 and "空きが足りません" in r.stderr and "何も変更していません" in r.stderr, r.stdout + r.stderr
    assert "Docker の箱の置き場（/dev/fakevm）" in r.stdout and "足りません" in r.stdout
    _untouched(tmp_path, arglog)
    # 今ある箱を消した分は空くので、消す箱の大きさが分かれば足りる
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_DF_AVAIL_KB": "1000000",
                                       "FAKE_DU_KB": "3800000"})
    assert r.returncode == 0, r.stdout + r.stderr


def test_restore_stops_when_the_host_place_is_short(tmp_path: Path):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    _host_df(tmp_path, 1000)
    bk = _make_backup_dir(tmp_path, tamper=False, extra=("unpacked_kb_users=2000000",))
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 1 and "空きが足りません" in r.stderr, r.stdout + r.stderr
    assert "個人領域（/dev/fakehost）" in r.stdout
    _untouched(tmp_path, arglog)


def test_restore_continues_when_docker_space_is_unknown_and_counts_old_backups(tmp_path: Path):
    """箱の置き場の空きが分からなければ、分からないと出して今の確かめで進む。大きさの記録の無い旧の控えは中身を数える。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n", missing_volume="ALL")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "空きは分かりません" in r.stdout and "確かめずに進みます" in r.stderr
    assert "大きさの記録が無いため、中身を数えています" in r.stdout
    assert (tmp_path / "users" / "payload.txt").read_text(encoding="utf-8") == "restored"
    assert not _marker(tmp_path).exists()


def _launch(script: str, tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run([str(ROOT / "scripts" / script), "serve"], {**env, "PYTHON_BIN": _fake_python(tmp_path)})


def _interrupted_restore(tmp_path: Path):
    """箱を消した後の展開で止まった復元（印が残る）。"""
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    bk = _make_backup_dir(tmp_path, tamper=False)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest", "FAKE_XZF_FAIL": "1"})
    assert r.returncode == 1 and "展開に失敗しました" in r.stderr and "起動は断られます" in r.stderr, r.stdout + r.stderr
    assert "volume rm sherpa-wftest_pg" in _log(arglog)
    assert f"backup={bk}" in _marker(tmp_path).read_text(encoding="utf-8")
    return env, arglog, bk


def test_interrupted_restore_refuses_every_startup_path(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    for script in ENTRY_SCRIPTS:
        r = _launch(script, tmp_path, env)
        assert r.returncode == 78 and "復元が途中で止まっています" in r.stderr, (script, r.stdout, r.stderr)
        assert "STARTED" not in r.stdout and f"make restore FROM={bk}" in r.stderr, script
    r = _launch("start.sh", tmp_path, env)
    assert r.returncode == 1 and "復元が途中で止まっています" in r.stderr and "STARTED" not in r.stdout, r.stdout + r.stderr
    n = len(_log(arglog).splitlines())
    r = _run(["bash", "-c", COMMON + "sherpa_compose up -d"], env)
    assert r.returncode == 2 and "復元が途中で止まっています" in r.stderr
    assert len(_log(arglog).splitlines()) == n   # compose を呼ばない
    # 止める・表示は通す。別の名前の箱は断らない
    r = _run(["bash", "-c", COMMON + "sherpa_compose --profile ocr down"], env)
    assert r.returncode == 0, r.stderr
    r = _launch("run-api.sh", tmp_path, {**env, "COMPOSE_PROJECT_NAME": "sherpa-other"})
    assert r.returncode == 0 and "STARTED" in r.stdout, r.stderr


def test_rerun_with_the_same_backup_finishes_and_allows_startup(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 0 and "同じ控えなので、最初からやり直します" in r.stderr, r.stdout + r.stderr
    assert not _marker(tmp_path).exists()
    r = _launch("run-api.sh", tmp_path, env)
    assert r.returncode == 0 and "STARTED" in r.stdout, r.stderr


def test_rerun_with_another_backup_needs_the_typed_name(tmp_path: Path):
    env, arglog, bk = _interrupted_restore(tmp_path)
    with (bk / "MANIFEST").open("a", encoding="utf-8") as fh:   # 中身の違う控え
        fh.write("note=other\n")
    removed = _log(arglog).count("volume rm")
    r = _run([str(RESTORE), str(bk)], {**env, "YES": "1", "REPLACE": "sherpa-wftest"})
    assert r.returncode == 1 and "YES=1 では進めません" in r.stderr, r.stdout + r.stderr
    assert _log(arglog).count("volume rm") == removed and _marker(tmp_path).exists()
    r = subprocess.run([str(RESTORE), str(bk)], check=False, env={**env, "REPLACE": "sherpa-wftest"},
                       input="sherpa-wftest\n", capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert r.returncode == 0 and "違う控えで復元するなら" in r.stdout, r.stdout + r.stderr
    assert not _marker(tmp_path).exists()


def test_entry_scripts_and_systemd_units_go_through_the_guard():
    """アプリとワーカーを起こす入口（systemd のユニットが実行するものも）は、全部が復元の途中の印を見る。"""
    for script in (*ENTRY_SCRIPTS, "start.sh"):
        assert "if ! restore_guard; then" in (ROOT / "scripts" / script).read_text(encoding="utf-8"), script
    for unit in sorted((ROOT / "deploy" / "systemd").glob("*.service")):
        text = unit.read_text(encoding="utf-8")
        exec_start = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        assert exec_start and all(any(f"/scripts/{s} " in ln for s in ENTRY_SCRIPTS) for ln in exec_start), unit
        assert "RestartPreventExitStatus=78" in text, unit


def _copied_root(tmp_path: Path) -> Path:
    """設定ファイルの無いリポジトリの写し（既定の .env と既定の置き場を持たない）。"""
    import shutil
    root = tmp_path / "app"
    shutil.copytree(ROOT / "scripts", root / "scripts")
    shutil.copy2(ROOT / "docker-compose.yml", root / "docker-compose.yml")
    return root


@pytest.mark.parametrize("case", ["no-env-file", "configured-users-missing", "configured-derived-missing"])
def test_backup_refuses_to_make_an_empty_backup(tmp_path: Path, case: str):
    env, arglog = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    cmd = [str(BACKUP)]
    if case == "no-env-file":
        root = _copied_root(tmp_path)
        env.pop("SHERPA_ENV_FILE")
        env["COMPOSE_PROJECT_NAME"] = "sherpa-wftest"
        cmd = [str(root / "scripts" / "backup.sh")]
        needle = "設定ファイルがありません"
    elif case == "configured-users-missing":
        env["SHERPA_USERS_DIR"] = str(tmp_path / "no-such-users")
        needle = "設定に書かれた個人領域の置き場がありません"
    else:
        env["SHERPA_DERIVED_DIR"] = str(tmp_path / "no-such-derived")
        cmd.append("--with-derived")
        needle = "設定に書かれた派生物の置き場がありません"
    r = _run(cmd, env)
    assert r.returncode == 1 and needle in r.stderr and "作りません" in r.stderr, r.stdout + r.stderr
    assert not (tmp_path / "bk").exists() and "run --rm" not in _log(arglog)
    r = _run([*cmd, "--dry-run"], env)
    assert r.returncode == 0 and needle in r.stderr and "実行時は失敗します" in r.stderr


def test_backup_takes_unused_default_places_and_records_unpacked_sizes(tmp_path: Path):
    """書かれていない既定の置き場が無いだけ（まだ使っていない）なら空で取り、展開した後の大きさを目録へ書く。"""
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    root = _copied_root(tmp_path)
    env.pop("SHERPA_USERS_DIR")
    env["FAKE_DU_KB"] = "1234"
    r = _run([str(root / "scripts" / "backup.sh"), "--with-derived"], env)
    assert r.returncode == 0, r.stdout + r.stderr
    manifest = next((tmp_path / "bk").glob("*/MANIFEST")).read_text(encoding="utf-8")
    for key in ("unpacked_kb_pg=1234", "unpacked_kb_neo4j=1234", "unpacked_kb_es=1234"):
        assert key in manifest, manifest
    assert manifest.rstrip().endswith("complete=1")
    names = {p.name for p in next((tmp_path / "bk").glob("*")).iterdir()}
    assert {"users.tar.gz", "derived.tar.gz", "env"} <= names


@pytest.mark.parametrize("include", [False, True])
def test_check_only_warns_about_absent_derived_without_touching_destination(tmp_path, include):
    bk = _make_backup_dir(tmp_path, tamper=False)
    derived = tmp_path / "derived"
    derived.mkdir()
    previous = derived / "previous.md"
    previous.write_text("previous")
    if include:
        archive = bk / "derived.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(tmp_path / "payload.txt", arcname="current.md")
        with (bk / "MANIFEST").open("a") as manifest:
            manifest.write(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  derived.tar.gz\n")
    env = dict(PATH=os.environ["PATH"], SHERPA_DERIVED_DIR=str(derived), SHERPA_DOCKER="/nonexistent")
    result = _run([str(RESTORE), "--check", str(bk)], env)
    assert result.returncode == 0 and "復元は行っていません" in result.stdout
    assert ("派生物は含まれていません" in result.stderr) is not include
    if not include:
        assert "SHERPA_DERIVED_DIR" in result.stderr and "取り込み直し" in result.stderr
    assert list(derived.iterdir()) == [previous] and previous.read_text() == "previous"


def test_without_derived_archive_overlapping_users_are_rejected_before_any_restore(tmp_path):
    script = RESTORE.read_text()
    start = script.index("check_restore_target()")
    end = script.index("# 複製（", start)
    assert end < script.index("place_marker()")
    checks = """
set -eu
ROOT=$PWD
. scripts/lib/run-common.sh
fail() { echo "$*" >&2; }
path_contains() { sherpa_path_within "$2" "$1"; }
paths_overlap() { sherpa_paths_overlap "$1" "$2"; }
PLUGINS=""
STAMP=now
""" + script[start:end]
    source = tmp_path / "archive"
    source.mkdir()
    (source / "users.tar.gz").touch()
    env = dict(PATH=os.environ["PATH"], SRC=str(source), USERS=str(tmp_path / "users"),
               DERIVED=str(tmp_path / "users" / "derived"))
    result = _run(["bash", "-c", checks], env)
    assert result.returncode == 1 and "個人領域と派生物の復元先が重なっています" in result.stderr
    assert not (tmp_path / "users").exists()
