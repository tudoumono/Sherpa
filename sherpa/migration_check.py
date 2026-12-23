"""移行前後の公開データを読み取りだけで照合する。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import PurePosixPath
import re
import stat
import sys

from . import corpus_docs, safe_open, scope_infer, store, worlds
from .ingest import archive_extract, resolve_settings, source_guard, world_neo4j, world_neo4j_meta
from .store import replace_rows
from .es import indices
from .ingest.graph import valid_rel_parts
from .publication import binding, graph_sources, manifest, state

OK, FAILED, UNKNOWN = "一致", "要対応", "未確認"


def _step(report, name, fn, *args):
    try:
        report[name] = fn(*args)
    except Exception as exc:
        report[name] = [UNKNOWN, type(exc).__name__]


def _index(world, live):
    meta, failed = indices._index_meta_read(world, timeout=5)
    if failed:
        return [UNKNOWN, "索引情報を取得できません"]
    if meta is None:
        return [FAILED, "索引なし"]
    count = indices.count(world)
    if type(count) is not int:
        return [UNKNOWN, "断片数を確認できません"]
    if not live.get("sig"):
        return [UNKNOWN, f"公開署名なし・断片 {count} 件"]
    if meta.get("content_sig") != live["sig"]:
        return [FAILED, "公開署名と不一致"]
    if not count or count != meta.get("doc_count"):
        return [FAILED, f"断片 {count} 件・記録件数と不一致または空"]
    return [OK, count]


def _graph(world, live):
    if live.get("graph_pending"):
        return [FAILED, "グラフの再構築が未完了です"]
    if live.get("graph_source") is not None and not graph_sources.matches(world, live):
        return [FAILED, "グラフの原本、公開先または世代が一致しません"]
    env = world_neo4j._env()
    counts = {}
    issue = world_neo4j_meta.check_graph_counts(
        world, env["uri"], env["user"], env["pw"], source_guard._marks_value(world), counts=counts)
    if issue:
        return [FAILED, {"era_mismatch": "保存形式が異なります", "no_stamp": "件数記録なし",
                         "count_mismatch": "グラフの件数が不一致",
                         "build_marks_changed": "ビルド定義が異なります"}.get(issue, "グラフの整合性エラー")]
    return [OK, world_neo4j.GRAPH_SCHEMA_ERA, counts["nodes"], counts["edges"]]


def _markdown(world, documents):
    root = worlds.derived_dir(world) / "md"
    hashes = {}
    print("  Markdown を照合中", file=sys.stderr, flush=True)
    missing = 0
    for n, row in enumerate(documents, 1):
        if n % 5000 == 0:
            print(f"  台帳 {n} / {len(documents)} 件", file=sys.stderr, flush=True)
        if not row["md_path"]:
            continue
        name = row["name"]
        parts = valid_rel_parts(name + ".md")
        if not parts:
            return [FAILED, "台帳に無効な相対パスがあります"]
        try:
            fd = safe_open.open_file_nofollow_walk(root, parts)
        except FileNotFoundError:
            missing += 1
            continue
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                missing += 1
                continue
            hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    if missing:
        return [FAILED, f"欠損または空 {missing} 件"]
    return [OK, len(hashes), manifest.digest(hashes)]


def _missing_documents(world, files, documents):
    """台帳にない原本だけ、取り込み時と同じ分類で登録対象かを確認する。"""
    listed = {d["name"] for d in documents}
    absent = files.keys() - listed
    archives = worlds.derived_dir(world) / "archives"
    expected = {name for name in listed if name in files and archive_extract.archive_kind(name)}
    remaining = {}
    if expected:
        fd = safe_open.open_file_nofollow_walk(archives.parent, ["archive_manifest.json"])
        with os.fdopen(fd, "rb") as stream:
            records = json.load(stream)
        for name in expected:
            record = records[name]
            if record.get("last_sync_error") or record.get("status") != "ok":
                raise ValueError("展開記録を確認できません")
            remaining[name] = int(record["extracted_count"])
    if not absent and not expected and not archives.exists() and not archives.is_symlink():
        return 0
    root = worlds.world_dir(world)
    if not root:
        raise FileNotFoundError
    failed = {d["rel"] for d in store.list_failed_docs(world)}

    def missing():
        if absent:
            for p, name in scope_infer.safe_files(root, strict=True):
                if name in absent and name not in failed:
                    yield p, name
        if archives.is_symlink():
            raise ValueError("展開先を確認してください")
        if archives.is_dir():
            for p, name in scope_infer.safe_files(archives, strict=True):
                for parent in PurePosixPath(name).parents:
                    key = parent.as_posix()
                    if key in remaining:
                        remaining[key] -= 1
                        break
                if name not in listed and name not in failed:
                    yield p, name

    missing_rows = sum(1 for _ in corpus_docs._iter_world_documents(
        world, root=root, files=missing(), originals=True))
    if any(remaining.values()):
        return None
    return missing_rows


def _ledger(world, live, report):
    row = store.get_world(world)
    if not row or not row.get("last_sig") or not row.get("last_manifest"):
        report["取り込み記録"] = [FAILED, "署名または原本明細なし"]
    elif row["last_sig"] != live.get("sig"):
        report["取り込み記録"] = [FAILED, "公開署名と不一致"]
    elif not manifest.matches_settings(row["last_manifest"], resolve_settings.signature_of(world), live["sig"]):
        report["取り込み記録"] = [FAILED, "原本明細または解析設定が公開時と異なります"]
    else:
        sizes = {k: v[2] for k, v in row["last_manifest"].items()}
        report["取り込み記録"] = [OK, len(sizes), manifest.digest(sizes)]
    report["台帳の公開番号"] = [OK, replace_rows.shown_ingest_no(world)]
    docs = store.list_documents(world)
    _step(report, "Markdown", _markdown, world, docs)
    if not docs:
        return [FAILED, "台帳が空です"]
    if row and row.get("last_manifest"):
        missing = _missing_documents(world, row["last_manifest"], docs)
        if missing is None:
            return [FAILED, "書庫の展開件数が記録と異なります"]
        if missing:
            return [FAILED, f"台帳に対応する行がない原本 {missing} 件。変換状況を確認してください"]
    return [OK, len(docs), manifest.digest([(d["name"], d["status"]) for d in docs])]


def _originals(world, live, report):
    previous = state.files(world, live) or {}
    missing = sum(not isinstance(v, list) or len(v) != 4 or not isinstance(v[3], str)
                  or not re.fullmatch("[0-9a-f]{64}", v[3]) for v in previous.values())
    if missing or not previous:
        report["原本ハッシュ"] = [FAILED, f"欠損 {missing} 件" if previous else "公開時の明細なし"]
        return [UNKNOWN, "公開時のハッシュ不足"]
    report["原本ハッシュ"] = [OK, len(previous), manifest.digest({k: v[2:] for k, v in previous.items()})]
    print(f"  原本 {len(previous)} 件を照合中", file=sys.stderr, flush=True)
    sig, current, access = manifest.scan(world, hash_only=previous)
    added, removed, changed = manifest.content_changes(previous, current)
    if removed or changed:
        return [FAILED, f"追加 {added}・削除 {removed}・変更 {changed} 件"]
    expected = live.get("verified_source_sig", live.get("sig"))
    if not manifest.matches_settings(previous, resolve_settings.signature_of(world), expected):
        return [FAILED, "公開時の明細または解析設定が署名と一致しません"]
    if added:
        print(f"  追加 {added} 件は公開済みの索引の照合対象外です。", file=sys.stderr)
        current = {name: current[name] for name in previous}
        sig = manifest.source_signature(current, resolve_settings.signature_of(world))
    if sig != expected or access != live.get("access"):
        return ["要再照合", len(current), "内容一致・日時または読み取り条件に差異。原本を再照合してください"]
    return [OK, len(current)]


def inspect_world(world):
    data = state.read(world)
    live = (data or {}).get("live") or {}
    if not live.get("id") or live.get("slot") not in ("A", "B"):
        return {"公開先": [FAILED, "公開IDまたは公開先なし。以降は未確認"]}
    if data.get("busy") or live.get("status") != "ready":
        return {"公開先": [UNKNOWN, "公開作業中または準備未完了"]}
    report = {"公開先": [OK, live["slot"], live["id"]],
              "原本識別情報": [OK, live["sig"]] if live.get("sig") else [FAILED, "公開署名なし"],
              "読み取り条件": [OK, live["access"]] if live.get("access") else [FAILED, "記録なし"]}
    with binding.bind(world, live):
        if replace_rows.unfinished_state(world):
            report["入れ替え"] = [UNKNOWN, "未完了の取り込みがあります"]
        _step(report, "資料台帳", _ledger, world, live, report)
        _step(report, "原本の内容と状態", _originals, world, live, report)
        print("  Elasticsearch と Neo4j を確認中", file=sys.stderr, flush=True)
        _step(report, "Elasticsearch", _index, world, live)
        _step(report, "Neo4j", _graph, world, live)
        if state.read(world) != data:
            report["公開先"] = [UNKNOWN, "検査中に公開記録が変わりました"]
    return report


def inspect_all():
    reports = {}
    for row in store.list_worlds_db(connect_timeout=5, statement_timeout_ms=10000):
        world = row["world_id"]
        if not worlds.valid_world(world):
            raise ValueError("world")
        print(f"{world} を確認中", file=sys.stderr, flush=True)
        try:
            reports[world] = inspect_world(world)
        except Exception as exc:
            reports[world] = {"公開先": [UNKNOWN, type(exc).__name__]}
    return reports
