"""外部アプリ用の公開範囲の選択・根拠の照合。"""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .audit import _AuditScope
from .auth import _enforce_world_scope, require_api_key
from .common import router
from .inventory import Page, clean, inventory
from .request_id import _XRequestIdIn

World = Annotated[str, Field(min_length=1, max_length=100)]
Name = Annotated[str, Field(min_length=1, max_length=4096)]
Version = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Key = Annotated[dict, Depends(require_api_key)]


class Folder(BaseModel):
    name: str
    path: str
    has_children: bool


class Folders(BaseModel):
    folders: list[Folder]
    next_cursor: str | None


class Scoped(BaseModel, extra="forbid"):
    world: World
    scope_paths: list[Name] = Field(min_length=1, max_length=100)

    def prefixes(self):
        return tuple(sorted({clean(p) + "/" for p in self.scope_paths}))


class Document(BaseModel, extra="forbid"):
    doc_id: Name
    version: Version


class StatusRequest(Scoped):
    documents: list[Document] = Field(min_length=1, max_length=100)


class Status(BaseModel):
    doc_id: str
    status: Literal["unchanged", "changed", "unavailable"]


class StatusResponse(BaseModel):
    documents: list[Status]


class ChangesRequest(Scoped):
    cursor: str | None = Field(None, max_length=24000)
    limit: int = Field(100, ge=1, le=500)


class ChangesResponse(BaseModel):
    mode: Literal["snapshot"] = "snapshot"
    documents: list[Document]
    next_cursor: str | None


@router.get("/folders", response_model=Folders)
def ext_folders(request: Request, world: World, key: Key, parent: str = Query("", max_length=4096),
                cursor: str | None = Query(None, max_length=24000), limit: int = Query(100, ge=1, le=500),
                x_request_id: str | None = _XRequestIdIn):
    """読める公開原本を含む直下のフォルダ。親の省略は階層の入口。"""
    with _AuditScope(request, "ext_api.folders", "ext_folders") as audit:
        _enforce_world_scope(request, key, world)
        audit.resource_id = world
        if parent:
            clean(parent)
        view = inventory(world)
        page = Page(view, key, ["folders", parent], limit, cursor)
        rows, token = page.collect(view.folders(parent, page.after), "name")
        audit.detail["result_count"] = len(rows)
        return {"folders": rows, "next_cursor": token}


@router.post("/changes", response_model=ChangesResponse)
def ext_changes(req: ChangesRequest, request: Request, key: Key, x_request_id: str | None = _XRequestIdIn):
    """版付き一覧。全ページを取得してから前回と照合する。409 なら途中結果を破棄する。"""
    with _AuditScope(request, "ext_api.changes", "ext_changes") as audit:
        _enforce_world_scope(request, key, req.world)
        audit.resource_id = req.world
        prefixes = req.prefixes()
        view = inventory(req.world)
        page = Page(view, key, ["changes", prefixes], req.limit, req.cursor)
        rows, token = page.collect(view.documents(prefixes, page.after), "doc_id")
        audit.detail["result_count"] = len(rows)
        return {"documents": rows, "next_cursor": token}


@router.post("/doc/status", response_model=StatusResponse)
def ext_doc_status(req: StatusRequest, request: Request, key: Key, x_request_id: str | None = _XRequestIdIn):
    """指定された原本の版を照合。開示できない理由を区別せず、障害時は成功を返さない。"""
    with _AuditScope(request, "ext_api.doc_status", "ext_doc_status") as audit:
        prefixes = req.prefixes()
        audit.resource_id = req.world
        view = None
        try:
            _enforce_world_scope(request, key, req.world)
            view = inventory(req.world)
        except HTTPException as exc:
            if exc.status_code not in (403, 404, 409):
                raise
        rows = []
        for item in req.documents:
            version = view.version(item.doc_id) if view and item.doc_id.startswith(prefixes) else None
            if version is None and view and item.doc_id.startswith(prefixes) and view.archive_member(item.doc_id):
                from .doc import document_version
                version = document_version(req.world, item.doc_id)
            status = "unavailable" if version is None else "unchanged" if version == item.version else "changed"
            rows.append({"doc_id": item.doc_id, "status": status})
        audit.detail["result_count"] = len(rows)
        return {"documents": rows}
