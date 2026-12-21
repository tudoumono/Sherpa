from datetime import UTC, datetime

import pytest

from sherpa import ops_resources


def test_disk_measurement_ignores_symlinks(tmp_path):
    target = tmp_path / "target"
    nested = target / "child"
    nested.mkdir(parents=True)
    (nested / "item").write_bytes(b"123")
    (target / "file-link").symlink_to(nested / "item")
    (target / "dir-link").symlink_to(nested, target_is_directory=True)
    assert ops_resources.measure_disk_target(target, lambda: False) == 3
    assert ops_resources.measure_disk_target(target / "dir-link", lambda: False) is None


def test_cancelling_within_one_directory_discards_partial_size(tmp_path):
    for i in range(10):
        (tmp_path / str(i)).write_bytes(b"123")
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks >= 4

    assert ops_resources.measure_disk_target(tmp_path, cancelled) is None
    assert checks == 4


def test_disk_usage_keeps_exclusion_and_distinguishes_missing_from_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path / "derived"))
    monkeypatch.setenv("SHERPA_OBSERVATION_DIR", str(tmp_path / "observations"))
    monkeypatch.setenv("RUN_DIR", str(tmp_path / "run"))
    (tmp_path / "derived").mkdir()
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "activity.log").write_bytes(b"123")
    workers = [{"state": "running"}]
    monkeypatch.setattr(ops_resources.worker_status.store_workers, "list_live", lambda role: workers)
    with ops_resources._disk_lock, pytest.raises(ops_resources.Measuring, match="別の計測"):
        ops_resources.disk_usage()
    with pytest.raises(ops_resources.Measuring, match="取り込み"):
        ops_resources.disk_usage()
    workers.clear()
    result = ops_resources.disk_usage()
    assert datetime.fromisoformat(result["at"]).tzinfo == UTC
    assert result["items"] == [
        {"label": "解析結果", "bytes": 0},
        {"label": "OCR 観測記録", "bytes": None},
        {"label": "ログ・稼働記録", "bytes": 3},
    ]
