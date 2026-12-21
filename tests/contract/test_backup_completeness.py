"""一部のストアだけを復元して起動可能にしない。"""
from __future__ import annotations

import hashlib
import tarfile
from pathlib import Path

import pytest

from test_backup_restore import (
    BACKUP, RESTORE, _log, _make_backup_dir, _marker, _named_env, _run, _untouched,
)

pytestmark = pytest.mark.contract


def _fixture(tmp_path):
    env, log = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    env.update(YES="1", REPLACE="sherpa-wftest")
    return env, log, _make_backup_dir(tmp_path, False)


@pytest.mark.parametrize("store", ["pg", "neo4j", "es"])
@pytest.mark.parametrize("defect", ["missing", "empty", "other"])
def test_bad_store_stops_before_changes_even_with_matching_checksums(tmp_path, store, defect):
    env, log, folder = _fixture(tmp_path)
    archive = folder / "volumes" / f"sherpa-wftest_{store}.tar.gz"
    manifest = folder / "MANIFEST"
    lines = [line for line in manifest.read_text().splitlines() if not line.endswith(archive.name)]
    if defect == "missing":
        archive.unlink()
    else:
        if defect == "empty":
            with tarfile.open(archive, "w:gz"):
                pass
        else:
            other = "pg" if store != "pg" else "es"
            archive.write_bytes(archive.with_name(f"sherpa-wftest_{other}.tar.gz").read_bytes())
        lines.append(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  volumes/{archive.name}")
    manifest.write_text("\n".join(lines) + "\n")
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode == 1 and archive.name in result.stderr
    _untouched(tmp_path, log)


def test_check_command_never_restores_or_starts_containers(tmp_path):
    env, log, folder = _fixture(tmp_path)
    result = _run(["make", "backup-check", f"FROM={folder}"], env)
    assert result.returncode == 0, result.stderr
    assert all(name in result.stderr for name in ("PostgreSQL", "Neo4j", "Elasticsearch"))
    assert not _log(log) and "復元は行っていません" in result.stdout
    _untouched(tmp_path, log)


def test_backup_without_pg_data_never_marks_complete(tmp_path):
    env, log = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    with tarfile.open(Path(f"{log}.pg.tar.gz"), "w:gz"):
        pass
    result = _run([str(BACKUP)], env)
    assert result.returncode == 1 and "PostgreSQL" in result.stderr
    assert "complete=1" not in next((tmp_path / "bk").glob("*/MANIFEST")).read_text()


def test_failed_comparison_keeps_startup_blocked(tmp_path):
    env, log, folder = _fixture(tmp_path)
    env["FAKE_COMPARE_FAIL"] = "1"
    result = _run([str(RESTORE), str(folder)], env)
    assert result.returncode == 1 and "照合に失敗" in result.stderr
    assert "dzf /b/sherpa-wftest_pg.tar.gz" in _log(log)
    assert "volume rm sherpa-wftest_neo4j" not in _log(log)
    assert _marker(tmp_path).exists() and (tmp_path / "users" / "u1.txt").exists()


def test_no_graph_database_stops_backup(tmp_path):
    env, log = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    with tarfile.open(Path(f"{log}.neo4j.tar.gz"), "w:gz") as archive:
        archive.add(log.with_name("args.log.pg.tar.gz"), arcname="databases/system/neostore")
    result = _run([str(BACKUP)], env)
    assert result.returncode == 1 and "Neo4j" in result.stderr
    assert "complete=1" not in next((tmp_path / "bk").glob("*/MANIFEST")).read_text()


def test_truncated_header_in_users_fails_before_restore(tmp_path):
    import gzip

    env, log, folder = _fixture(tmp_path)
    users = folder / "users.tar.gz"
    manifest = folder / "MANIFEST"
    before = hashlib.sha256(users.read_bytes()).hexdigest()
    with tarfile.open(users, "w:gz", format=tarfile.USTAR_FORMAT) as archive:
        for name in ("one", "two"):
            archive.add(tmp_path / "payload.txt", arcname=name)
    users.write_bytes(gzip.compress(gzip.decompress(users.read_bytes())[:1150]))
    manifest.write_text(manifest.read_text().replace(before, hashlib.sha256(users.read_bytes()).hexdigest()))
    assert _run([str(RESTORE), str(folder)], env).returncode == 1
    _untouched(tmp_path, log)


@pytest.mark.parametrize("target", ["/external", "alias/../other"])
def test_external_link_in_users_does_not_create_complete_backup(tmp_path, target):
    env, _ = _named_env(tmp_path, "COMPOSE_PROJECT_NAME=sherpa-wftest\n")
    (tmp_path / "users" / "alias").symlink_to(".")
    (tmp_path / "users" / "outside").symlink_to(target)
    result = _run([str(BACKUP)], env)
    assert result.returncode == 1 and "リンク" in result.stderr
    assert "complete=1" not in next((tmp_path / "bk").glob("*/MANIFEST")).read_text()
