"""検索データの公開先と確認済み原本の永続化。"""
from __future__ import annotations

import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime

import psycopg
from psycopg.types.json import Jsonb

from sherpa import store
from sherpa.store.db import _connect

from . import binding, manifest


def _error(code, text):
    from fastapi import HTTPException
    return HTTPException(code, text)


def now():
    return datetime.now(UTC).isoformat()


def read(world):
    try:
        with _connect() as c:
            return _read(c, world)
    except psycopg.errors.UndefinedTable:
        return None


def _read(c, world):
    row = c.execute("SELECT state FROM public.search_publications WHERE world=%s", (world,)).fetchone()
    return row["state"] if row else None


def files(world, slot):
    with _connect() as c:
        row = c.execute(
            "SELECT files FROM public.search_publication_files WHERE world=%s AND slot=%s AND generation=%s",
            (world, slot["slot"], slot["id"])).fetchone()
    return row["files"] if row else None


def _save_files(c, world, slot, items):
    c.execute(
        "INSERT INTO public.search_publication_files(world,slot,generation,files) VALUES (%s,%s,%s,%s) "
        "ON CONFLICT(world,slot) DO UPDATE SET generation=excluded.generation,files=excluded.files",
        (world, slot["slot"], slot["id"], Jsonb(items)))


def new_slot(name, settings):
    return {"slot": name, "id": str(uuid.uuid4()), "settings": settings, "status": "building",
            "updated_at": None, "published_at": None, "sig": None}


def ensure(world):
    from . import runtime

    existing = read(world)
    if existing:
        return existing
    row = store.get_world(world)
    if not row:
        raise _error(404, "登録フォルダがありません。")
    slot = new_slot("A", runtime.existing(world))
    timestamp = str(row["last_synced_at"]) if row.get("last_synced_at") else None
    slot.update(status="ready", legacy_cache=True, updated_at=timestamp, published_at=timestamp, sig=row.get("last_sig"))
    initial = row.get("last_manifest")
    if slot["sig"]:
        sig, current, access = manifest.scan(world)
        if sig == slot["sig"] and (initial is None or not any(manifest.changes(initial, current).values())):
            initial = current
            slot["access"] = access
    with _connect() as c:
        data = _insert(c, world, slot)
        if data and initial is not None:
            _save_files(c, world, slot, initial)
        return data or _read(c, world)


def _insert(c, world, slot):
    """最初の公開状態を保存する。既にあれば何も変えずに None。"""
    data = {"world": world, "mode": "important", "live": slot, "standby": None,
            "busy": False, "revision": 0}
    inserted = c.execute(
        "INSERT INTO public.search_publications(world,state) VALUES (%s,%s) ON CONFLICT DO NOTHING RETURNING world",
        (world, Jsonb(data))).fetchone()
    return data if inserted else None


def begin(c, world, slot):
    """新規登録の行を作る接続で、使う設定を保存する。中断後の再開も同じ設定を使う。"""
    if not _insert(c, world, slot):
        raise _error(409, "公開状態が変わりました。もう一度確認してください。")


def save(c, data, actor, action, *, target=None, items=None, failed=False):
    world = data["world"]
    if items is not None and action != "recheck":
        target.pop("graph_source", None)
        target.pop("graph_pending", None)
        target.pop("verified_source_sig", None)
        target.pop("verified_at", None)
    revision = data["revision"]
    data["revision"] += 1
    with c.transaction():
        row = c.execute(
            "UPDATE public.search_publications SET state=%s WHERE world=%s AND (state->>'revision')::bigint=%s "
            "RETURNING world", (Jsonb(data), world, revision)).fetchone()
        if not row:
            raise _error(409, "公開状態が変わりました。もう一度確認してください。")
        if items is not None:
            _save_files(c, world, target, items)
        elif action == "delete" and not failed:
            c.execute("DELETE FROM public.search_publication_files WHERE world=%s AND slot=%s",
                      (world, target["slot"]))
        store._audit_insert(c, actor, "publication." + action, "world", world,
                            detail={"slot": (target or data["live"])["slot"], "revision": data["revision"],
                                    "mode": data["mode"], "live": data["live"]["slot"]},
                            outcome="error" if failed else "success")


@contextmanager
def locked(world, *, initialize=True):
    """構築中の確定記録を残し、接続断後は次の管理操作で未完了の処理を隔離する。"""
    with _connect(autocommit=True) as c:
        lock = c.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired",
                         ("publication:" + world,)).fetchone()
        if not lock["acquired"]:
            raise _error(409, "公開操作が進行中です。")
        data = _read(c, world)
        if not initialize:
            yield c, data
            return
        data = data or ensure(world)
        if data["busy"]:
            interrupted(c, data, "system")
        yield c, data


def interrupted(c, data, actor):
    target = data[data.pop("target")]
    data.update(busy=False, failure="処理を完了できませんでした。状態と処理状況を確認してください。")
    if target is not data["live"]:
        target["status"] = "failed"
    save(c, data, actor, "interrupted", target=target, failed=True)


def requires_confirmation(world):
    data = read(world)
    if not data:
        return False
    if data["busy"] or data["mode"] == "manual":
        return True
    if data["mode"] == "auto":
        return False
    previous = files(world, data["live"])
    _, current, _ = manifest.scan(world, previous)
    return manifest.major(previous, current)


def _updated(world, data, expected):
    """取り込んだ署名 `expected` の原本を確かめ、保存する公開状態と明細を返す（保存はしない）。"""
    target = data["live"]
    sig, items, access = manifest.scan(world, files(world, target))
    if sig != expected:
        raise _error(409, "更新中に原本が変わりました。再度取り込んでください。")
    from sherpa.es import missing_vectors
    target.setdefault("metrics", {})["vectors_missing"] = missing_vectors.count_missing_vectors(world)
    target.update(id=str(uuid.uuid4()), sig=sig, access=access, updated_at=now(), status="ready")
    target["published_at"] = target.get("published_at") or target["updated_at"]
    return data, items


def save_update(c, data, items):
    save(c, data, "system", "sync", target=data["live"], items=items)


def record_update(world, *, locked_state=None):
    if not read(world):
        return
    with (nullcontext(locked_state) if locked_state else locked(world)) as (c, data):
        save_update(c, *_updated(world, data, (store.get_world(world) or {}).get("last_sig")))


def first_update(world, sig):
    """初回の取り込みなら、成功と同じトランザクションで `save_update` に渡す内容を返す。初回でなければ None。
    走査に時間がかかるため、トランザクションの前に呼ぶ。"""
    live = binding.current(world) or {}
    if live.get("status") != "ready" or live.get("sig") is not None:
        return None
    return _updated(world, read(world), sig)


def clear(world, *, locked_state=None, unregistered=False):
    """公開状態を消す。`unregistered` では、確認後に登録されたフォルダの状態を消さずに 409 で止める。"""
    if not read(world):
        return
    with (nullcontext(locked_state) if locked_state else locked(world)) as (c, data), c.transaction():
        row = c.execute("DELETE FROM public.search_publications WHERE world=%s "
                        "AND (state->>'revision')::bigint=%s "
                        "AND NOT (%s AND EXISTS (SELECT 1 FROM public.worlds WHERE world_id=%s)) RETURNING world",
                        (world, data["revision"], unregistered, world)).fetchone()
        if not row:
            raise _error(409, "公開状態が変わりました。もう一度確認してください。")
        store._audit_insert(c, "system", "publication.clear", "world", world)
