"""ログ管理の上限・保存期限・書き手の競合・診断の安全性。"""
from __future__ import annotations

import gzip
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import pytest

from sherpa import log_files as files
from sherpa import log_maintenance as maintenance
from sherpa.log_settings import effective


def _inspect(root, policy):
    maintenance.maintain(root, policy, verify=lambda: nullcontext(effective(policy)))


def test_short_workers_rotate_existing_oversized_log_on_first_message(tmp_path):
    path = tmp_path / "convert.log"
    path.write_bytes(b"A" * (files.MIB + 1))
    files.publish(tmp_path, {"log_max_mb": 1})
    files.append(path, b"next\n")
    archive, = tmp_path.glob("convert-*.log")
    assert archive.stat().st_size == files.MIB + 1
    assert path.read_bytes() == b"next\n"


def test_shared_writers_and_compression_keep_every_record(tmp_path):
    path = tmp_path / "embed.log"
    policy = {"log_max_mb": 1}
    files.publish(tmp_path, policy)
    rows = [f"{i} ".encode() + b"a" * 60000 + b"\n" for i in range(80)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = [pool.submit(files.append, path, row) for row in rows[:40]]
        tasks.append(pool.submit(maintenance.maintain, tmp_path, policy))
        tasks.extend(pool.submit(files.append, path, row) for row in rows[40:])
        for task in tasks:
            task.result()
    _inspect(tmp_path, policy)
    got = path.read_bytes().splitlines(True)
    for archive in tmp_path.glob("embed-*.log.gz"):
        got.extend(gzip.decompress(archive.read_bytes()).splitlines(True))
    assert sorted(got) == sorted(rows)
    assert not list(tmp_path.glob("embed-*.log"))


def test_idle_file_expiry_is_based_on_last_write_not_compression_time(tmp_path):
    policy = {"log_retention_days": 1, "log_usage_retention_days": 3, "log_error_retention_days": 5}
    for name in ["api.log", "usage.log", "errors.log", "audit.log", "unmanaged.log"]:
        path = tmp_path / name
        path.write_text("old")
        past = time.time() - 2 * 86400
        os.utime(path, (past, past))
    _inspect(tmp_path, policy)
    assert not list(tmp_path.glob("api-*.log*"))
    assert (tmp_path / "api.log").stat().st_size == 0
    for stem in ["usage", "errors"]:
        archive, = tmp_path.glob(f"{stem}-*.log.gz")
        assert abs(archive.stat().st_mtime - past) < 1
        assert gzip.decompress(archive.read_bytes()) == b"old"
    _inspect(tmp_path, {**policy, "log_usage_retention_days": 1})
    assert not list(tmp_path.glob("usage-*.log*"))
    assert list(tmp_path.glob("errors-*.log.gz"))
    assert (tmp_path / "unmanaged.log").read_text() == (tmp_path / "audit.log").read_text() == "old"


def test_total_limit_warns_and_only_removes_oldest_managed_archives(tmp_path):
    policy = effective({"log_total_mb": 10, "log_max_mb": 5})
    older = tmp_path / "usage-20261201-000001.log.gz"
    newer = tmp_path / "errors-20261201-000002.log.gz"
    for path in [older, newer, tmp_path / "api.log", tmp_path / "audit-20261201-000003.log"]:
        with path.open("wb") as fp:
            fp.truncate(4 * files.MIB)
    earlier = time.time() - 60
    os.utime(older, (earlier, earlier))
    assert maintenance.status(tmp_path, policy)["over_limit"]
    _inspect(tmp_path, policy)
    status = maintenance.status(tmp_path, policy)
    assert status["early_deletion_at"] and not status["over_limit"]
    assert not older.exists() and newer.exists()
    assert status["total_bytes"] == 8 * files.MIB
    assert (tmp_path / "audit-20261201-000003.log").exists()
    assert (tmp_path / "api.log").stat().st_size == 4 * files.MIB


def test_write_failure_records_only_safe_metadata_and_recovers(tmp_path):
    path = tmp_path / "api.log"
    target = tmp_path / "private"
    target.write_text("keep")
    path.symlink_to(target)
    with pytest.raises(OSError):
        files.append(path, b"do not expose")
    status = maintenance.status(tmp_path, {})
    assert status["last_error"] and status["last_error_at"]
    assert "private" not in str(status) and "do not expose" not in str(status)
    assert target.read_text() == "keep"
    path.unlink()
    files.append(path, b"next")
    assert path.read_bytes() == b"next"


def test_archive_name_collision_never_overwrites_compressed_or_linked_files(tmp_path):
    path = tmp_path / "codex.log"
    path.write_bytes(b"one")
    files.split(path, 1)
    first, = tmp_path.glob("codex-*.log")
    compressed = first.with_suffix(".log.gz")
    first.rename(compressed)
    path.write_bytes(b"two")
    files.split(path, 1)
    assert compressed.read_bytes() == b"one"
    assert next(tmp_path.glob("codex-*.log")).read_bytes() == b"two"


def test_previous_policy_cannot_prune_after_extension(tmp_path):
    from threading import Event

    path = tmp_path / "convert-20261201-000001.log"
    path.write_bytes(b"kept")
    past = time.time() - 2 * 86400
    os.utime(path, (past, past))
    maintenance.maintain(tmp_path, {"log_retention_days": 1}, Event(),
                         verify=lambda: nullcontext(effective({"log_retention_days": 30})))
    assert path.read_bytes() == b"kept"


def test_cleanup_protects_active_compression_and_unrelated_files(tmp_path):
    import fcntl

    archive = tmp_path / "api-20261201-000001.log"
    archive.write_bytes(b"log")
    tmp = tmp_path / f".{archive.name}.compress-abcdefgh"
    other = tmp_path / ".other.log.compress-abcdefgh"
    other.write_bytes(b"unrelated")
    with tmp.open("wb") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        maintenance._clear_interrupted(tmp_path)
        assert tmp.exists()
    maintenance._clear_interrupted(tmp_path)
    assert not tmp.exists() and archive.exists() and other.exists()


def test_prune_waits_for_newly_rotated_archive_to_be_compressed(tmp_path):
    policy = effective({"log_total_mb": 10, "log_max_mb": 5})
    old = tmp_path / "errors-20261201-000001.log.gz"
    with old.open("wb") as fp:
        fp.truncate(6 * files.MIB)
    snapshot = maintenance.inventory(tmp_path)
    new = tmp_path / "api-20261201-000002.log"
    with new.open("wb") as fp:
        fp.truncate(5 * files.MIB)
    maintenance._prune(tmp_path, policy, time.time(), snapshot)
    assert old.exists() and new.exists()
    _inspect(tmp_path, policy)
    assert old.exists() and new.with_suffix(".log.gz").exists()


@pytest.mark.parametrize("identical", [True, False])
def test_recover_interrupted_publication_only_if_identical(tmp_path, identical):
    raw = tmp_path / "api-20261201-000001.log"
    gz = raw.with_suffix(".log.gz")
    raw.write_bytes(b"sample")
    gz.write_bytes(gzip.compress(b"sample" if identical else b"other"))
    _inspect(tmp_path, {})
    assert raw.exists() is not identical and gz.exists()
    assert bool(maintenance.status(tmp_path, {})["last_error"]) is not identical


def test_mismatched_archive_does_not_block_other_cleanup(tmp_path):
    raw = tmp_path / "api-20261201-000001.log"
    raw.write_bytes(b"unverified")
    raw.with_suffix(".log.gz").write_bytes(gzip.compress(b"different"))
    for i in range(3):
        with (tmp_path / f"errors-20261201-00000{i}.log.gz").open("wb") as fp:
            fp.truncate(4 * files.MIB)
    _inspect(tmp_path, {"log_total_mb": 10, "log_max_mb": 5})
    assert raw.exists() and raw.with_suffix(".log.gz").exists()
    assert len(list(tmp_path.glob("errors-*.log.gz"))) == 2
