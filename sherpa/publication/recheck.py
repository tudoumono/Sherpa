"""公開中の索引を保持したまま復元先の原本を照合する。"""
from __future__ import annotations

import logging
import threading
from contextlib import ExitStack
from uuid import uuid4

import psycopg
from fastapi import HTTPException

from sherpa import ops_search_checks, path_rules, store, update_wait, worlds
from sherpa.es import indices
from sherpa.ingest import resolve_settings, source_scan
from sherpa.store import replace_rows

from . import binding, manifest, progress, state

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_results = {}


class Blocked(Exception):
    """管理者に表示できる停止理由。"""


def _token(world, data, access):
    live = data["live"]
    return manifest.digest([world, live["slot"], live["id"], live.get("sig"), access, data["revision"]])


def current_context(world, data):
    if not data or not data.get("live"):
        raise Blocked("公開時の記録がないため再照合できません。検索データの公開状態を確認してください。")
    live = data["live"]
    root = worlds.world_dir(world)
    if not root:
        raise Blocked("登録フォルダを開けません。参照先と読み取り権限を確認してください。")
    rules = path_rules.rules_for(world)
    token = _token(world, data, manifest.reading_conditions(world, root, rules))
    return dict(token=token, slot=live["slot"], root_path=str(root), rule_count=len(rules.items))


def latest(world):
    data = state.read(world)
    try:
        context = current_context(world, data)
    except Blocked as exc:
        return dict(status="idle", token="", message=str(exc))
    except Exception:
        return dict(status="idle", token="", message="登録フォルダまたは除外設定を確認できません。")
    with _lock:
        saved = _results.get(world)
    if saved and (saved[0] == context["token"] or saved[1]["status"] in {"queued", "running"}):
        view = {**context, **saved[1]}
        if view["status"] == "running":
            view["message"] = progress.message(world, "recheck") or view["message"]
        return view
    return dict(context, status="idle", message="")


def start(world, actor, token, tasks):
    """受け付けた時点から処理の終わりまで、更新前の待機の対象に数える。"""
    with ExitStack() as held:
        held.enter_context(update_wait.synchronous_work(publication=world))
        return _accept(world, actor, token, tasks, held)


def _accept(world, actor, token, tasks, held):
    try:
        view = current_context(world, state.read(world))
    except Blocked as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(503, "登録フォルダまたは除外設定を確認できません。") from None
    if not token or token != view["token"]:
        raise HTTPException(409, "公開先、登録フォルダまたは設定が変わりました。最新の状態で確認してください。")
    with _lock:
        current = _results.get(world)
        if current and current[1]["status"] in {"queued", "running"}:
            raise HTTPException(409, "この登録フォルダは再照合中です。")
        store.audit(actor, "publication.recheck_start", "world", world)
        queued = dict(status="queued", message="原本の再照合を受け付けました。")
        _results[world] = (token, queued, manifest.digest(token))
        tasks.add_task(_run, world, actor, token, held.pop_all())
    return {**view, **queued}


def check_hashes(previous):
    if not previous or any(not isinstance(v, list) or len(v) != 4 or not v[3] for v in previous.values()):
        raise Blocked("公開時の原本のハッシュが不足しています。日時とサイズだけでは照合できないため変更していません。")


def _match(previous, files):
    added, removed, changed = manifest.content_changes(previous, files)
    if removed or changed:
        raise Blocked(f"原本に追加 {added} 件、削除 {removed} 件、内容変更 {changed} 件があります。記録は変更していません。")
    return {name: files[name] for name in previous} if added else files


def needed(world, live, previous, files, sig, access):
    """公開時と同じ内容で、原本の識別情報だけが変わったときに再照合を案内する。"""
    expected = live.get("verified_source_sig", live.get("sig"))
    if not expected or (sig == expected and access == live.get("access")):
        return False
    try:
        check_hashes(previous)
        matched = _match(previous, files)
    except Blocked:
        return False
    if matched == previous and access == live.get("access"):
        return False
    return manifest.matches_settings(previous, resolve_settings.signature_of(world), expected)


def check_settings(world, live, previous):
    if not live.get("sig"):
        raise Blocked("公開時の原本の識別情報がありません。公開記録を確認してください。")
    expected = live.get("verified_source_sig", live.get("sig"))
    resolve = resolve_settings.signature_of(world)
    if not manifest.matches_settings(previous, resolve, expected):
        raise Blocked("公開時と解析機能の版や解決設定が異なるため、原本の再照合だけでは復旧できません。")
    return resolve


def check_index(world, live):
    row = store.get_world_status_row(world)
    if not row or not live.get("sig") or row.get("last_sig") != live["sig"] or resolve_settings.pending(row):
        raise Blocked("取り込み記録と公開先が一致しないか、未反映の解決設定があります。")
    meta, failed = indices._index_meta_read(world)
    if failed or not meta or meta.get("content_sig") != live["sig"]:
        raise Blocked("公開中の索引と取り込み記録の一致を確認できません。Elasticsearch の復元先を確認してください。")
    count = indices.count(world)
    if type(count) is not int or count <= 0 or meta.get("doc_count") != count:
        raise Blocked("公開中の索引の件数と保存された件数の一致を確認できません。")


def _confirm(world, data, token):
    if data["busy"] or data["live"]["status"] != "ready" or current_context(world, data)["token"] != token:
        raise Blocked("公開中の検索データまたは読み取り条件が変更されました。最新の状態で確認してください。")


def _verify_and_save(c, world, data, actor, token, stages):
    live = data["live"]
    if replace_rows.unfinished_state(world) or c.execute(
            "SELECT 1 FROM ingest_runs WHERE version=%s AND status IN ('queued','extracting') LIMIT 1",
            (world,)).fetchone():
        raise Blocked("未完了の取り込みがあります。取り込み状況を確認してください。")
    previous = state.files(world, live)
    # 復元先では日時とサイズが一致しても、保存済みのハッシュを流用しない。
    check_hashes(previous)
    resolve = check_settings(world, live, previous)
    sig, files, access = manifest.scan(world, hash_only=previous)
    progress.report("内容と解析設定を照合中", len(files))
    matched = _match(previous, files)
    added = len(files) - len(matched)
    if _token(world, data, access) != token:
        raise Blocked("照合中に登録フォルダまたは読み取り条件が変更されました。")
    detail = f"公開時の {len(matched)} 件の相対パスと内容が一致しました。"
    if added:
        detail += f"追加の {added} 件は公開対象に含めていません。"
    stages.append(dict(label="原本の照合", status="ok", detail=detail))
    progress.report("全文索引を確認中")
    check_index(world, live)
    stages.append(dict(label="全文索引", status="ok", detail="公開時の索引の印と件数が一致しました。"))
    final = source_scan.world_state(world, progress=progress.counter("照合中の原本変更を確認中"))
    if not final.scan or not final.scan.walk.complete or final[0] != sig:
        raise Blocked("照合中に原本が変わりました。記録は変更していません。")
    _confirm(world, data, token)
    # sig は既存の ES と取り込み台帳の照合用。復元先の読み取りに使う署名だけを分ける。
    stamp = live.get("graph_source")
    verified = manifest.source_signature(matched, resolve) if added else sig
    live.update(verified_source_sig=verified, access=access, id=str(uuid4()), verified_at=state.now())
    if stamp and stamp.get("sig") == sig and stamp.get("access") == access:
        stamp["id"] = live["id"]
    elif stamp:
        live["graph_pending"] = True
    progress.report("照合結果を保存中", len(files))
    state.save(c, data, actor, "recheck", target=live, items=matched)
    return len(matched)


def _publish(world, token, result):
    with _lock:
        saved = _results.get(world)
        origin = saved[2] if saved and saved[1]["status"] in {"queued", "running"} else manifest.digest(token)
        _results[world] = (token, dict(result), origin)


def matches_job(world, token, reference):
    with _lock:
        saved = _results.get(world)
        return bool(saved and saved[0] == token and saved[2] == reference)


def _run(world, actor, token, held):
    with held, progress.track(world, "recheck"):
        _execute(world, actor, token)


def _execute(world, actor, token):
    stages = []
    result = dict(status="running", message="原本の内容を照合しています。")
    _publish(world, token, result)
    try:
        with state.locked(world, initialize=False) as (c, data):
            if not data:
                raise Blocked("公開時の記録がありません。")
            _confirm(world, data, token)
            live = data["live"]
            with binding.exclusive(world, live["slot"]), binding.bind(world, live), store.world_lock(world, timeout_ms=3000):
                count = _verify_and_save(c, world, data, actor, token, stages)
            result = dict(status="running", verified=True, files=count, message="MCP で全文検索を確認しています。")
            progress.report("MCP で全文検索を確認中")
            token = _token(world, data, live["access"])
            _publish(world, token, result)
            with binding.bind(world, live):
                row = ops_search_checks.verify_es_only(world, actor)
            stages.extend(row["stages"])
            if row["status"] == "ok":
                result.update(status="completed", message="MCP の全文検索で同じ資料の本文を取得しました。")
            else:
                result.update(status="incomplete", message=row.get("reason") or "MCP の全文検索を確認できません。")
    except Exception as exc:
        _log.warning("Source recheck: %s", type(exc).__name__)
        message = "原本の読み取りとデータベースの接続を確認してください。"
        if isinstance(exc, Blocked):
            message = str(exc)
        elif isinstance(exc, (HTTPException, psycopg.errors.LockNotAvailable)):
            message = "原本の読み取りと、実行中の取り込み・公開・検索を確認してやり直してください。"
        if result.get("verified"):
            result.update(status="incomplete", message="記録は更新済みです。MCP の接続と全文検索を確認してください。")
        else:
            result.update(status="failed", message=message)
    _publish(world, token, dict(result, stages=stages))
    store.audit(actor, "publication.recheck_finish", "world", world, detail={"status": result["status"]})
