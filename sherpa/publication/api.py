"""登録フォルダの検索データを管理する。"""
from __future__ import annotations

import time
from copy import deepcopy
from contextlib import ExitStack, nullcontext
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from sherpa import store, update_wait
from sherpa.deps import _current_user, _require_admin
from sherpa.grep_tool import valid_world

from . import manifest, progress, state

router = APIRouter(prefix="/admin/publication", tags=["管理者:検索データの公開"])


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["build", "refresh", "switch", "delete", "update", "mode", "search"]
    token: str = Field(min_length=1, max_length=128)
    mode: Literal["auto", "important", "manual"] | None = None
    slot: Literal["A", "B"] | None = None
    query: str = Field(default="", max_length=1000)
    overwrite: StrictBool = False
    approved: StrictBool = False


def _admin(request, world):
    actor = _require_admin(_current_user(request))["uid"]
    if not valid_world(world) or not store.get_world_root(world):
        raise HTTPException(404, "登録フォルダがありません。")
    return actor


def _slot(world, slot):
    from . import models, runtime

    if not slot:
        return None
    info = runtime.inspect_slot(world, slot)
    visible = {k: slot.get(k) for k in ("id", "slot", "updated_at", "published_at", "status")}
    for key in ("provider", "model", "dimensions", "documents", "errors", "missing", "bytes",
                "cache_bytes", "reused", "embedded", "details", "blocked", "status", "graph_format_mismatch"):
        if key in info:
            visible[key] = info[key]
    visible["endpoint"] = models.display_endpoint(slot.get("settings") or {})
    if slot["status"] != "ready":
        visible["status"] = slot["status"]
    return visible


def _diff(previous, items):
    changes = manifest.changes(previous, items)
    result = {k: sorted(v)[:100] for k, v in changes.items()}
    result["counts"] = {k: len(v) for k, v in changes.items()}
    result["major"] = manifest.major(previous, items)
    return result


def _blocked(slot, view, sig, access, changes):
    if not slot:
        return []
    reasons = list(view.get("blocked") or [])
    if slot["status"] != "ready" or view["status"] == "failed":
        reasons.append("構築が完了していません。")
    if slot.get("verified_source_sig", slot["sig"]) != sig or access != slot.get("access") or any(changes["counts"].values()):
        reasons.append("原本または読み取り条件が変わりました。差分を取り込んでください。")
    if view.get("missing"):
        reasons.append("ベクトル未作成の資料があります。")
    if view.get("errors") and view["errors"] >= max(1, view.get("documents") or 0):
        reasons.append("読み取り結果を確認できません。")
    return reasons


def _snapshot(data, *, verify=False):
    from . import recheck, runtime

    world = data["world"]
    live, standby = data["live"], data["standby"]
    previous = state.files(world, live)
    sig, items, access = manifest.scan(world, None if verify else previous)
    progress.report("公開中の検索データを確認中")
    settings = runtime.settings(world)
    active = _diff(previous, items)
    public = _slot(world, live)
    if live.get("graph_pending"):
        public["graph_pending"] = True
    if not data["busy"] and live["status"] == "ready":
        public["source_recheck_needed"] = recheck.needed(world, live, previous, items, sig, access)
    del previous
    if standby:
        progress.report("待機中の検索データを確認中")
    changes = _diff(state.files(world, standby), items) if standby else active
    other = _slot(world, standby)
    blocked = _blocked(standby, other, sig, access, changes)
    progress.report("差分と空き容量を確認中")
    token = manifest.digest([data["revision"], sig, access, manifest.digest(items), settings,
                             live["id"], standby and standby["id"], blocked,
                             other and [other.get(k) for k in ("errors", "missing", "documents")]])
    view = {"world": world, "mode": data["mode"], "busy": data["busy"], "failure": data.get("failure"),
            "live": public, "standby": other, "changes": changes, "live_changes": active,
            "next": {k: settings.get(k) for k in ("provider", "model", "dimensions")},
            "blocked": blocked, "token": token, **runtime.capacity(world, data)}
    return view, (sig, items, access), settings


@router.get("/{world}")
def status(world: str, request: Request):
    _admin(request, world)
    view = request.query_params.get("view", "full")
    if view == "summary":
        from .overview import summary
        return summary(world)
    task = "status:" + request.query_params.get("check", "")[:64]
    if view == "progress":
        return {"message": progress.message(world, task)}
    if view != "full":
        raise HTTPException(400, "確認方法を選択してください。")
    with progress.track(world, task):
        return _status(world)


def _status(world):
    data = state.ensure(world)
    if data["busy"]:
        try:
            with state.locked(world) as (_, data):
                pass
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
    return _snapshot(data)[0]


def _search(data, cmd, view, actor):
    from . import runtime

    slot = next((s for s in [data["live"], data["standby"]] if s and s["slot"] == cmd.slot), None)
    if not slot or not cmd.query.strip():
        raise HTTPException(422, "検索データと検索語を指定してください。")
    if slot is data["standby"] and view["blocked"]:
        raise HTTPException(409, "待機中のデータを確認してください。")
    start = time.monotonic()
    store.audit(actor, "publication.search", "world", data["world"], detail={"slot": cmd.slot})
    view["results"] = runtime.search(data["world"], slot, cmd.query.strip())
    view["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    return view


def _switch(c, data, actor, expected):
    from . import binding, runtime

    world = data["world"]
    if not data["standby"]:
        raise HTTPException(409, "待機中の検索データがありません。")
    runtime.verify_target(world, data["standby"], actor)
    view = _snapshot(data, verify=True)[0]
    if view["token"] != expected or view["blocked"]:
        raise HTTPException(409, "切り替え条件が変わりました。もう一度確認してください。")
    with ExitStack() as locks:
        for name in ("A", "B"):
            locks.enter_context(binding.exclusive(world, name))
        data["live"], data["standby"] = data["standby"], data["live"]
        data["live"]["published_at"] = state.now()
        data["failure"] = None
        state.save(c, data, actor, "switch")


def _target(data, cmd, settings):
    live = data["live"]
    if cmd.action == "update":
        result = deepcopy(live)
        result.update(id=state.new_slot(live["slot"], settings)["id"])
        return "live", result
    other = data["standby"]
    if cmd.action == "build":
        if other and not cmd.overwrite:
            raise HTTPException(409, "待機中の検索データを置き換える確認が必要です。")
        return "standby", state.new_slot("B" if live["slot"] == "A" else "A", settings)
    if not other or (cmd.slot and cmd.slot != other["slot"]):
        raise HTTPException(409, "待機中のデータを指定してください。")
    if cmd.action == "delete":
        return "standby", other
    result = state.new_slot(other["slot"], deepcopy(other["settings"]))
    result["legacy_cache"] = other.get("legacy_cache", False)
    return "standby", result


def _work(c, data, cmd, actor, snapshot):
    from . import binding, runtime

    view, source, settings = snapshot
    if cmd.action != "delete" and view["free_bytes"] < view["required_bytes"]:
        raise HTTPException(507, "構築に必要な空き容量がありません。")
    if cmd.action == "update" and not cmd.approved and (
            data["mode"] == "manual" or data["mode"] == "important" and view["live_changes"]["major"]):
        raise HTTPException(409, "差分の反映には管理者の確認が必要です。")
    key, target = _target(data, cmd, settings)
    world = data["world"]
    with binding.exclusive(world, target["slot"]):
        if cmd.action != "delete":
            runtime.preflight(world, target, actor, data["live"])
        data.update(busy=True, target=key, failure=None)
        if key == "standby":
            data[key] = target
        state.save(c, data, actor, cmd.action + "_started", target=target)
        try:
            if cmd.action == "delete":
                runtime.delete(world, target)
                data["standby"] = None
                items = None
            else:
                runtime.build(world, target, cmd.action, actor)
                sig, items, access = manifest.scan(world, source[1])
                if (sig, items, access) != source or runtime.changed(settings, runtime.settings(world)):
                    raise HTTPException(409, "構築中に原本または設定が変わりました。再確認してください。")
                target.update(status="ready", sig=sig, access=access, updated_at=state.now())
                data[key] = target
        except Exception:
            state.interrupted(c, data, actor)
            raise
        data.pop("target")
        data["busy"] = False
        state.save(c, data, actor, cmd.action, target=target, items=items)
    if data["mode"] == "auto" and cmd.action == "build":
        fresh = _snapshot(data)[0]
        if not fresh["blocked"] and not fresh["standby"].get("errors"):
            _switch(c, data, actor, fresh["token"])


@router.post("/{world}")
def operate(world: str, cmd: Command, request: Request):
    actor = _admin(request, world)
    operation = nullcontext() if cmd.action in {"search", "mode"} else update_wait.synchronous_work(publication=world)
    with operation, state.locked(world) as (c, data):
        if cmd.action not in {"search", "mode"} and c.execute(
                "SELECT 1 FROM ingest_runs WHERE version=%s AND status IN ('queued','extracting') LIMIT 1",
                (world,)).fetchone():
            raise HTTPException(409, "取り込みが完了してから操作してください。")
        snapshot = _snapshot(data)
        view = snapshot[0]
        if cmd.token != view["token"]:
            raise HTTPException(409, "原本・設定または公開状態が変わりました。もう一度確認してください。")
        if cmd.action == "search":
            return _search(data, cmd, view, actor)
        if cmd.action == "mode":
            if not cmd.mode:
                raise HTTPException(422, "公開方法を指定してください。")
            data["mode"] = cmd.mode
            state.save(c, data, actor, "mode")
        elif cmd.action == "switch":
            if view["blocked"]:
                raise HTTPException(409, "切り替え条件を確認してください。")
            if cmd.slot and (data["standby"] or {}).get("slot") != cmd.slot:
                raise HTTPException(409, "待機中のデータだけを公開できます。")
            _switch(c, data, actor, cmd.token)
        else:
            _work(c, data, cmd, actor, snapshot)
        return _snapshot(data)[0]
