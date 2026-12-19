"""個人ワークスペース API（sherpa/routers/workspace.py）の応答スキーマ。"""
from __future__ import annotations

from pydantic import BaseModel


class WorkspaceFileRow(BaseModel):
    """個人 workspace のファイル一覧（GET /workspace/files）。`created_at`/`expires_at` は文字列。"""
    id: int
    rel_path: str
    size_bytes: int
    origin: str | None = None
    created_at: str
    expires_at: str | None


class WorkspaceFilesListResponse(BaseModel):
    files: list[WorkspaceFileRow]


class WorkspaceFileUploadResponse(BaseModel):
    ok: bool
    id: int
    rel_path: str
    size_bytes: int
    sha256: str


class WorkspaceFileDeleteResponse(BaseModel):
    ok: bool
    id: int
    rel_path: str
    physical_deleted: bool = True
