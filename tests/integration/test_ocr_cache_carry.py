"""`scripts/ocr/ocr_cache_carry.py`（make ocr-cache-export／ocr-cache-import）: 書き出しと読み込みで同じ行が戻る・目録が合わなければ何も入れない・
ほかのエンジンの設定の行は入れない・既にある行は上書きしない。本物の Postgres（試験の使い捨て DB）を使う。名前は架空。"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Json

from sherpa import store
from sherpa.ingest import ocr_engine
from sherpa.store import ocr_jobs

_SPEC = importlib.util.spec_from_file_location(
    "ocr_cache_carry_cli", Path(__file__).resolve().parents[2] / "scripts" / "ocr/ocr_cache_carry.py")
CARRY = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = CARRY
_SPEC.loader.exec_module(CARRY)

OTHER_PROFILE = "sha256:" + "e" * 64
CREATED = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=timezone.utc)


def _payload(text: str) -> dict:
    line = ocr_engine.EngineLine(text=text, confidence=0.93, bbox=[1, 2, 30.5, 40], line_id="l1")
    return ocr_engine.OCRPrediction(observations=[line]).to_payload()


def _put(world: str, fingerprint: str, profile: str, payload: dict) -> None:
    with ocr_jobs._connect() as connection:
        connection.execute(
            "INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (world, fingerprint, profile, ocr_jobs._result_hash(payload), Json(payload), CREATED))


def _rows(*worlds: str) -> dict[tuple, tuple]:
    with ocr_jobs._connect() as connection:
        return {
            (row["world"], row["input_fingerprint"], row["engine_profile_hash"]):
                (row["result_hash"], json.dumps(row["result_payload"], sort_keys=True), row["created_at"])
            for row in connection.execute(
                "SELECT * FROM ocr_result_cache WHERE world = ANY(%s)", (list(worlds),)).fetchall()
        }


def _clear(*worlds: str) -> None:
    with ocr_jobs._connect() as connection:
        connection.execute("DELETE FROM ocr_result_cache WHERE world = ANY(%s)", (list(worlds),))


@pytest.fixture()
def carried(tmp_path):
    """架空の資料フォルダに今の設定の取り置き 2 件とほかの設定の 1 件を置いて書き出し、DB からは消した状態を返す。"""
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    world, moved = "test-ocr-carry-" + uuid.uuid4().hex[:12], "test-ocr-carry-new-" + uuid.uuid4().hex[:12]
    profile = ocr_engine.profile_hash()
    _put(world, "sha256:" + "1" * 64, profile, _payload("画面の見出し A_01"))
    _put(world, "sha256:" + "2" * 64, profile, _payload("帳票の項目 B_02"))
    _put(world, "sha256:" + "3" * 64, OTHER_PROFILE, _payload("古い設定の結果"))
    before = _rows(world)
    data = tmp_path / "carry" / "ocr-cache.jsonl.gz"
    out = io.StringIO()
    assert CARRY.main(["export", "--world", world, "--out", str(data)], stdout=out) == 0
    assert "書き出しました: 3 件（今のエンジンの設定の行 2 件・ほかの設定の行 1 件）" in out.getvalue()
    assert world not in out.getvalue()
    _clear(world)
    yield world, moved, data, before
    _clear(world, moved)


def test_export_then_import_brings_back_the_same_rows_of_the_current_profile_only(carried):
    world, _moved, data, before = carried
    out = io.StringIO()
    assert CARRY.main(["import", str(data)], stdout=out) == 0
    assert "ほかの設定の行（入れません）: 1 件" in out.getvalue()
    assert "読み込みました: 2 件（既にあった 0 件は上書きしていません）" in out.getvalue()
    assert world not in out.getvalue()
    assert _rows(world) == {key: value for key, value in before.items() if key[2] != OTHER_PROFILE}
    manifest = json.loads(CARRY.manifest_path(data).read_text(encoding="utf-8"))
    assert manifest["rows"] == 3 and manifest["engine_profile"]["hash"] == ocr_engine.profile_hash()
    assert manifest["engine_profiles"] == {ocr_engine.profile_hash(): 2, OTHER_PROFILE: 1}


def test_manifest_that_does_not_match_stops_without_inserting_anything(carried):
    world, _moved, data, _before = carried
    path = CARRY.manifest_path(data)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**manifest, "content_sha256": "sha256:" + "0" * 64}), encoding="utf-8")
    assert CARRY.main(["import", str(data)], stdout=io.StringIO()) == 1
    assert _rows(world) == {}

    path.write_text(json.dumps(manifest), encoding="utf-8")
    with gzip.open(data, "rb") as stream:
        lines = stream.readlines()
    with gzip.open(data, "wb") as stream:
        stream.writelines(lines[1:])
    assert CARRY.main(["import", str(data)], stdout=io.StringIO()) == 1
    assert _rows(world) == {}


def test_existing_rows_are_not_overwritten(carried):
    world, _moved, data, before = carried
    kept = _payload("今の環境で読んだ結果")
    _put(world, "sha256:" + "1" * 64, ocr_engine.profile_hash(), kept)
    out = io.StringIO()
    assert CARRY.main(["import", str(data)], stdout=out) == 0
    assert "読み込みました: 1 件（既にあった 1 件は上書きしていません）" in out.getvalue()
    rows = _rows(world)
    assert rows[(world, "sha256:" + "1" * 64, ocr_engine.profile_hash())][0] == ocr_jobs._result_hash(kept)
    assert rows[(world, "sha256:" + "2" * 64, ocr_engine.profile_hash())] == before[(world, "sha256:" + "2" * 64, ocr_engine.profile_hash())]


def test_map_moves_rows_to_the_new_world_name_and_check_inserts_nothing(carried):
    world, moved, data, before = carried
    assert CARRY.main(["import", str(data), "--map", f"{world}={moved}", "--check"], stdout=io.StringIO()) == 0
    assert _rows(world, moved) == {}
    out = io.StringIO()
    assert CARRY.main(["import", str(data), "--map", f"{world}={moved}"], stdout=out) == 0
    assert "資料フォルダの名前を付け替える行（今の設定の行のうち）: 2 件" in out.getvalue() and moved not in out.getvalue()
    assert _rows(world) == {}
    assert _rows(moved) == {(moved, key[1], key[2]): value for key, value in before.items() if key[2] != OTHER_PROFILE}
    assert CARRY.main(["import", str(data), "--map", "no-equal-sign"], stdout=io.StringIO()) == 2


_OLD_SCHEMA = """
CREATE TABLE ocr_jobs (id BIGSERIAL PRIMARY KEY, world TEXT NOT NULL, canonical_generation_id TEXT NOT NULL);
INSERT INTO ocr_jobs (world, canonical_generation_id) VALUES ('test-old', 'gen-1');
CREATE TABLE ocr_documents (world TEXT NOT NULL, source_rel_path TEXT NOT NULL, reflected_at TIMESTAMPTZ,
                            PRIMARY KEY (world, source_rel_path));
INSERT INTO ocr_documents (world, source_rel_path, reflected_at) VALUES ('test-old', 'a.xlsx', now());
CREATE TABLE ocr_refresh_runs (id BIGSERIAL PRIMARY KEY, world TEXT NOT NULL);
INSERT INTO ocr_refresh_runs (world) VALUES ('test-old');
"""
_OLD_CACHE = """
CREATE TABLE ocr_result_cache (world TEXT NOT NULL, input_fingerprint TEXT NOT NULL, engine_profile_hash TEXT NOT NULL,
    result_hash TEXT NOT NULL, result_payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (world, input_fingerprint, engine_profile_hash));
"""


@pytest.fixture()
def old_db():
    """古い版の形の OCR の表だけを持つ使い捨ての DB の接続文字列を返す（試験の後に消す）。"""
    base = os.environ.get("SHERPA_PG_DSN", "")
    name = f"sherpa_ocr_carry_{uuid.uuid4().hex[:8]}"
    try:
        admin = psycopg.connect(base, autocommit=True, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"infra down: {exc.__class__.__name__}")
    try:
        admin.execute(f'CREATE DATABASE "{name}"')
        dsn = psycopg.conninfo.make_conninfo(base, dbname=name)
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(_OLD_SCHEMA)
        yield dsn
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def _snapshot(dsn: str) -> dict:
    with psycopg.connect(dsn) as connection:
        columns = connection.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='public' "
            "ORDER BY table_name, column_name").fetchall()
        tables = sorted({table for table, _column in columns})
        return {"columns": columns,
                "rows": {table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in tables}}


def _export_in_fresh_process(dsn: str, data: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "SHERPA_PG_DSN": dsn}
    return subprocess.run([sys.executable, str(_SPEC.origin), "export", "--out", str(data)],
                          env=env, capture_output=True, text=True, timeout=120)


def test_export_from_an_old_db_changes_no_table(old_db, tmp_path):
    payload = _payload("古い環境の結果")
    with psycopg.connect(old_db, autocommit=True) as connection:
        connection.execute(_OLD_CACHE)
        connection.execute(
            "INSERT INTO ocr_result_cache (world, input_fingerprint, engine_profile_hash, result_hash, result_payload) "
            "VALUES ('test-old', %s, %s, %s, %s)",
            ("sha256:" + "1" * 64, ocr_engine.profile_hash(), ocr_jobs._result_hash(payload), Json(payload)))
    before = _snapshot(old_db)
    data = tmp_path / "old.jsonl.gz"
    proc = _export_in_fresh_process(old_db, data)
    assert proc.returncode == 0, proc.stderr
    assert _snapshot(old_db) == before
    assert json.loads(CARRY.manifest_path(data).read_text(encoding="utf-8"))["rows"] == 1


def test_export_from_a_db_without_the_cache_table_stops_and_changes_nothing(old_db, tmp_path):
    before = _snapshot(old_db)
    data = tmp_path / "none.jsonl.gz"
    proc = _export_in_fresh_process(old_db, data)
    assert proc.returncode == 1
    assert "取り置きの表" in proc.stderr
    assert _snapshot(old_db) == before
    assert not data.exists() and not CARRY.manifest_path(data).exists()


def _combine(parts: list[Path], data: Path) -> None:
    """書き出した複数のファイルの中身をつないで、1 つの書き出し（中身と目録）にする。"""
    lines = [line for part in parts for line in gzip.open(part, "rb").read().splitlines(keepends=True)]
    with gzip.open(data, "wb") as stream:
        stream.writelines(lines)
    manifest = json.loads(CARRY.manifest_path(parts[0]).read_text(encoding="utf-8"))
    manifest.update(rows=len(lines), content_sha256="sha256:" + hashlib.sha256(b"".join(lines)).hexdigest())
    CARRY.manifest_path(data).write_text(json.dumps(manifest), encoding="utf-8")


@pytest.fixture()
def two_worlds(tmp_path):
    """2 つの架空の資料フォルダの取り置きを 1 つの書き出しにまとめ、DB からは消した状態を返す。"""
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    first, second, third = ("test-ocr-carry-" + uuid.uuid4().hex[:12] for _ in range(3))
    parts = []
    for world, text in ((first, "一つ目の結果"), (second, "二つ目の結果")):
        _put(world, "sha256:" + "1" * 64, ocr_engine.profile_hash(), _payload(text))
        parts.append(tmp_path / f"{text}.jsonl.gz")
        assert CARRY.main(["export", "--world", world, "--out", str(parts[-1])], stdout=io.StringIO()) == 0
    before = _rows(first, second)
    _clear(first, second)
    data = tmp_path / "both.jsonl.gz"
    _combine(parts, data)
    yield first, second, third, data, before
    _clear(first, second, third)


def test_map_that_would_mix_two_worlds_stops_without_inserting_anything(two_worlds):
    first, second, third, data, _before = two_worlds
    for spec in (f"{first}={third},{second}={third}", f"{first}={second}"):
        assert CARRY.main(["import", str(data), "--map", spec], stdout=io.StringIO()) != 0
        assert _rows(first, second, third) == {}


def test_map_that_swaps_two_worlds_keeps_them_apart(two_worlds):
    first, second, _third, data, before = two_worlds
    assert CARRY.main(["import", str(data), "--map", f"{first}={second},{second}={first}"], stdout=io.StringIO()) == 0
    swap = {first: second, second: first}
    assert _rows(first, second) == {(swap[key[0]], key[1], key[2]): value for key, value in before.items()}


def test_rows_of_another_profile_in_an_unreadable_shape_do_not_block_the_current_rows(tmp_path):
    try:
        store.init_schema()
    except Exception as exc:
        pytest.skip(f"infra down: {exc}")
    world = "test-ocr-carry-" + uuid.uuid4().hex[:12]
    try:
        _put(world, "sha256:" + "1" * 64, ocr_engine.profile_hash(), _payload("今の設定の結果"))
        _put(world, "sha256:" + "2" * 64, OTHER_PROFILE, {"schema": "ocr-engine-lines-v0", "lines": [{"t": "古い形"}]})
        before = _rows(world)
        data = tmp_path / "mixed.jsonl.gz"
        assert CARRY.main(["export", "--world", world, "--out", str(data)], stdout=io.StringIO()) == 0
        _clear(world)
        out = io.StringIO()
        assert CARRY.main(["import", str(data)], stdout=out) == 0
        assert "ほかの設定の行（入れません）: 1 件" in out.getvalue()
        assert _rows(world) == {key: value for key, value in before.items() if key[2] != OTHER_PROFILE}
    finally:
        _clear(world)


def test_map_whose_source_is_not_in_the_file_stops_without_inserting_anything(carried):
    world, moved, data, _before = carried
    absent = "test-ocr-carry-absent-" + uuid.uuid4().hex[:8]
    assert CARRY.main(["import", str(data), "--map", f"{absent}={moved}"], stdout=io.StringIO()) != 0
    assert _rows(world, moved, absent) == {}
