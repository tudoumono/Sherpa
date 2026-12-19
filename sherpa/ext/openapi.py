"""GET /ext/v1/openapi.json: `/ext/v1` 配下だけを抜いた OpenAPI 文書。
設計: docs/design/external-api.md
"""
from __future__ import annotations

from copy import deepcopy

from fastapi import Depends, Request
from fastapi.openapi.docs import get_swagger_ui_html

from sherpa.ext.audit import _AuditScope
from sherpa.ext.auth import PERMISSIONS, require_api_key, require_integration_session
from sherpa.ext.common import router


def _ext_openapi_subset(app) -> dict:
    """`app.openapi()` から `/ext/v1` 配下（admin・利用者キー管理を除く）のパスと、そこから到達可能な `components.schemas` だけを抜いた OpenAPI 文書。
    X-API-Key 認証のルート（convert/search/capabilities/doc・Codex ジョブ受付/状態/結果/取消の4本）のみを含める。
    """
    full = app.openapi()
    paths = {p: deepcopy(v) for p, v in full["paths"].items()
             if p in PERMISSIONS and p != "/ext/v1/openapi.json"}
    names = {"convert": "文書変換", "search": "資料検索", "doc": "原本ダウンロード", "codex": "AI調査"}
    for path, operations in paths.items():
        permission = PERMISSIONS[path]
        if not permission:
            continue
        for op in operations.values():
            op["description"] = f"必要な権限は「{names[permission]}」です。\n\n" + op.get("description", "")
            op["x-required-permission"] = permission
            forbidden = op["responses"].setdefault("403", {})
            forbidden["description"] = "機能または資料範囲の権限がありません"
            forbidden["content"] = {"application/json": {"schema": {
                "type": "object", "properties": {"detail": {"type": "string"}}}}}
            if path in ("/ext/v1/codex/jobs", "/ext/v1/search"):
                op["requestBody"]["content"]["application/json"]["example"] = {
                    "world": "example", "query": "申請手順", "scope_paths": ["手順書"]}
            if path == "/ext/v1/codex/jobs":
                op["responses"]["202"]["content"]["application/json"]["example"] = {
                    "job_id": "example-job", "status": "queued"}
    schemas = (full.get("components") or {}).get("schemas") or {}

    def _collect(obj, out: set):
        if isinstance(obj, dict):
            r = obj.get("$ref")
            if isinstance(r, str) and r.startswith("#/components/schemas/"):
                out.add(r.rsplit("/", 1)[1])
            for v in obj.values():
                _collect(v, out)
        elif isinstance(obj, list):
            for v in obj:
                _collect(v, out)

    need: set = set()
    _collect(paths, need)
    while True:
        more: set = set()
        for name in need:
            _collect(schemas.get(name, {}), more)
        if more <= need:
            break
        need |= more
    return {
        "openapi": full["openapi"],
        "info": {"title": "Slouch External API", "version": "1.0.0",
                 "description": "X-API-Key ヘッダーで認証します。AI調査は受付後、job_id で状態を確認し、完了後に結果を取得します。"},
        "paths": paths,
        "components": {
            "schemas": {n: schemas[n] for n in sorted(need) if n in schemas},
            "securitySchemes": {"ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
        },
        "security": [{"ApiKeyAuth": []}],
    }


def _schema(request: Request) -> dict:
    doc = _ext_openapi_subset(request.app)
    doc["servers"] = [{"url": request.scope.get("root_path", "").rstrip("/") or "/"}]
    return doc


@router.get("/keys/openapi.json", include_in_schema=False)
def session_schema(request: Request):
    require_integration_session(request)
    return _schema(request)


@router.get("/keys/docs", include_in_schema=False)
def session_docs(request: Request):
    require_integration_session(request)
    return get_swagger_ui_html(
        title="Slouch 外部連携", openapi_url="./openapi.json",
        swagger_js_url="../../../ui/vendor/swagger-ui-bundle.js",
        swagger_css_url="../../../ui/vendor/swagger-ui.css",
        swagger_favicon_url="../../../ui/vendor/swagger-ui-favicon.png",
        swagger_ui_parameters={"validatorUrl": None, "supportedSubmitMethods": []})


@router.get("/openapi.json", include_in_schema=False)
def ext_openapi(request: Request, key: dict = Depends(require_api_key)):
    with _AuditScope(request, "ext_api.openapi", "ext_openapi") as audit:
        doc = _schema(request)
        audit.detail["result_count"] = len(doc.get("paths") or {})
        return doc
