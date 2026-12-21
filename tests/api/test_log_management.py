"""管理者によるログ管理の保存・反映・権限。"""
from __future__ import annotations

import json
import os
import time

from fastapi.testclient import TestClient
from test_system_settings import _ADMIN, _clean_system_settings, _new_client, _put, admin, admin_pair

from sherpa import log_files, log_maintenance, store
from sherpa.api import app


def test_log_settings_validate_partial_updates_and_reject_stale_form(admin):
    logs = admin.get(_ADMIN).json()["logs"]
    headers = {"X-Slouch-Logs-Before": json.dumps({k: v["configured"] for k, v in logs.items()})}
    assert admin.put(_ADMIN, json={"log_max_mb": 10, "log_total_mb": 20}, headers=headers).status_code == 200
    assert _put(admin, {"log_max_mb": None}).status_code == 422
    assert admin.put(_ADMIN, json={"log_total_mb": 100}, headers=headers).status_code == 409
    assert admin.get(_ADMIN).json()["logs"]["log_total_mb"]["effective"] == 20
    assert _put(admin, {"log_max_mb": None, "log_total_mb": None}).status_code == 200


def test_status_and_saved_limits_apply_to_the_next_inspection(admin, tmp_path, monkeypatch):
    monkeypatch.setenv("RUN_DIR", str(tmp_path))
    assert TestClient(app).get("/admin/log-status").status_code == 401
    member, _ = _new_client("user", "logviewer")
    assert member.get("/admin/log-status").status_code == 403
    assert _put(admin, {"log_max_mb": 1, "log_total_mb": 10}).status_code == 200
    log_maintenance.maintain(tmp_path, store.get_system_settings())
    log = tmp_path / "api.log"
    log_files.append(log, b"x" * log_files.MIB)
    log_files.append(log, b"private-content")
    assert log.read_bytes() == b"private-content"
    result = admin.get("/admin/log-status")
    assert result.status_code == 200 and "private-content" not in result.text
    assert result.json()["total_bytes"] == log_files.MIB + len(b"private-content")
    assert next(r for r in result.json()["files"] if r["name"] == "api.log")["last_rotation"]

def test_deletion_uses_latest_saved_configuration(admin, tmp_path):
    from threading import Event

    path = tmp_path / "api-20261201-000001.log"
    path.write_bytes(b"preserved")
    old = time.time() - 86400 * 2
    os.utime(path, (old, old))
    assert _put(admin, {"log_retention_days": 30}).status_code == 200
    log_maintenance.maintain(tmp_path, {"log_retention_days": 1}, Event())
    assert path.read_bytes() == b"preserved"
    assert _put(admin, {"log_retention_days": 1}).status_code == 200
    log_maintenance.maintain(tmp_path, {"log_retention_days": 1}, Event())
    assert not path.exists()
