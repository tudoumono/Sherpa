"""B の台帳だけを専用スキーマに置く。原本、利用者、監査、取り込み履歴は共通。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

from psycopg import sql

from sherpa import store, worlds
from . import binding

_TABLES = {
    "worlds": "world_id", "documents": "version", "name_ledger": "world",
    "name_ledger_built": "world", "world_failed_docs": "world_id", "es_mark_sets": "world",
    "es_doc_marks": "world", "ingest_replacements": "world", "ocr_jobs": "world",
    "ocr_documents": "world", "ocr_refresh_runs": "world", "ocr_result_cache": "world",
}


def prepare(world):
    schema = sql.Identifier(binding.schema(world))
    with store._connect() as c:
        c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
        for name in _TABLES:
            c.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {}.{} (LIKE public.{} INCLUDING ALL)").format(
                schema, sql.Identifier(name), sql.Identifier(name)))
        c.execute(sql.SQL(
            "INSERT INTO {}.worlds(kb_id,world_id,root_path,label,storage_mode,resolve_settings) "
            "SELECT kb_id,world_id,root_path,label,storage_mode,resolve_settings FROM public.worlds "
            "WHERE world_id=%s ON CONFLICT(kb_id,world_id) DO UPDATE SET "
            "resolve_settings=excluded.resolve_settings,label=excluded.label,root_path=excluded.root_path"
        ).format(schema), (world,))


def check_schema(world):
    with store._connect() as c:
        rows = c.execute("SELECT tablename FROM pg_tables WHERE schemaname=%s",
                         (binding.schema(world),)).fetchall()
        if not _TABLES.keys() <= {r["tablename"] for r in rows}:
            raise RuntimeError("待機側の台帳が不完全です。再構築してください。")


def size(root):
    total = 0
    for directory, _, names in os.walk(root, followlinks=False):
        for name in names:
            try:
                total += (Path(directory) / name).lstat().st_size
            except FileNotFoundError:
                continue
    return total


def _checked_roots(world):
    root = store.get_world_root(world)
    if not root:
        raise RuntimeError("登録先がありません")
    source = Path(root["root_path"]).resolve(strict=True)
    roots = (worlds.derived_dir(world), worlds.observation_dir(world))
    for path in roots:
        if path.is_symlink() or path.parent.is_symlink() or worlds._paths_overlap(path, source):
            raise RuntimeError("原本と派生データの分離を確認できません")
        with binding.select(world, {"slot": "A" if binding.secondary(world) else "B"}):
            if any(worlds._paths_overlap(path, p) for p in (worlds.derived_dir(world), worlds.observation_dir(world))):
                raise RuntimeError("公開中のデータと保存先が重なっています")
    return roots


def discard(world):
    from sherpa import es_publish
    from sherpa.ingest import replace_guard, world_neo4j

    if binding.secondary(world):
        if binding.current(world)["status"] == "failed":
            with store._connect() as c:
                if not c.execute("SELECT to_regnamespace(%s) AS schema", (binding.schema(world),)).fetchone()["schema"]:
                    return
        check_schema(world)
    roots = _checked_roots(world)
    with store.world_lock(world), replace_guard.own_row(world, kind="delete") as row:
        if not es_publish.delete_world(world, row=row):
            raise RuntimeError("検索索引の削除を確認できません")
        env = world_neo4j._env()
        world_neo4j.delete_world(world, env["uri"], env["user"], env["pw"], row=row)
        for path in roots:
            if path.exists():
                shutil.rmtree(path)
        replace_guard.drop_own(row)
        with store._connect() as c:
            for table, field in _TABLES.items():
                if table != "worlds":
                    c.execute(sql.SQL("DELETE FROM {} WHERE {}=%s").format(
                        sql.Identifier(table), sql.Identifier(field)), (world,))
            c.execute("UPDATE worlds SET last_sig=NULL,last_manifest=NULL,last_doc_count=NULL,"
                      "last_synced_at=NULL,shown_ingest_no=0,last_scan_report=NULL WHERE world_id=%s", (world,))


def select_claim_registry(conn, world):
    """キューの受付時と取り込み中で同じ入れ替え行を使う。"""
    conn.execute("SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,0))", ("publication:" + world,))
    row = conn.execute("SELECT state FROM public.search_publications WHERE world=%s", (world,)).fetchone()
    if row and row["state"]["live"]["slot"] == "B":
        check_schema(world)
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(binding.schema(world))))
