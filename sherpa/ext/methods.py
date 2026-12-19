"""外部ジョブに明示的に許可された調べ方。"""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from pydantic import BaseModel

from sherpa import job_methods, store
from sherpa.ext.audit import _AuditScope
from sherpa.ext.auth import require_api_key
from sherpa.ext.common import router
from sherpa.ext.request_id import _REQUEST_ID_OPENAPI_HEADER, _XRequestIdIn


class ExtMethod(BaseModel):
    method_id: str
    label: str
    description: str
    default: bool
    revision: str


class ExtMethodsRes(BaseModel):
    methods: list[ExtMethod]


def available() -> bool:
    return any(job_methods.options(store._read_system_settings_fresh()))


@router.get("/methods", response_model=ExtMethodsRes, responses={200: {"headers": dict(_REQUEST_ID_OPENAPI_HEADER)}})
def ext_methods(request: Request, key: Annotated[dict, Depends(require_api_key)], x_request_id: str | None = _XRequestIdIn):
    """外部利用できる調べ方。識別子と改訂値は組でジョブに指定する。"""
    del x_request_id
    with _AuditScope(request, "ext_api.methods", "ext_methods") as audit:
        rows = [] if key.get("allowed_worlds") == [] else list(job_methods.options(store._read_system_settings_fresh()))
        audit.detail["result_count"] = len(rows)
        return {"methods": rows}
