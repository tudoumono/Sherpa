"""本番で DB の接続設定が1つも無いとき、DB に触る前に起動を拒否する（開発の既定の接続値へ黙って繋がない）。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import sherpa.api as api
from sherpa import store
from sherpa.ingest import background
from sherpa.startup import checks

pytestmark = pytest.mark.unit

_PG_ENV = ("SHERPA_PG_DSN", "DATABASE_URL", "PGPASSWORD", "POSTGRES_PASSWORD")


@pytest.fixture(autouse=True)
def _no_pg_env(monkeypatch):
    for k in _PG_ENV:
        monkeypatch.delenv(k, raising=False)


@pytest.mark.parametrize("key", _PG_ENV)
def test_production_with_any_pg_setting_starts(monkeypatch, key):
    monkeypatch.setenv("SHERPA_ENV", "production")
    monkeypatch.setenv(key, "x")
    checks._check_pg_config()


@pytest.mark.parametrize("blank", [None, "", "  "])
def test_production_without_pg_setting_is_refused_with_the_missing_names(monkeypatch, blank):
    monkeypatch.setenv("SHERPA_ENV", "production")
    if blank is not None:
        monkeypatch.setenv("SHERPA_PG_DSN", blank)
    with pytest.raises(RuntimeError, match="SHERPA_PG_DSN.*DATABASE_URL.*PGPASSWORD.*POSTGRES_PASSWORD"):
        checks._check_pg_config()


def test_dev_without_pg_setting_keeps_the_default(monkeypatch):
    monkeypatch.setenv("SHERPA_ENV", "dev")
    checks._check_pg_config()


def test_production_lifespan_stops_before_touching_the_db(monkeypatch):
    touched: list = []
    monkeypatch.setenv("SHERPA_ENV", "production")
    monkeypatch.setattr(store, "init_schema", lambda: touched.append("init_schema"))
    try:
        with pytest.raises(RuntimeError, match="DB の接続設定"):
            with TestClient(api.app):
                pass
    finally:
        background.start_accepting()
    assert touched == []
