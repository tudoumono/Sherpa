"""FastAPI アプリの入口。各 router を include し、起動時処理（`_warn_*`・シード・孤児掃除・TTL 掃除）の旧の入口（試験が使う・実体は `sherpa/startup/`）と `/ui` 配信を持つ。

API パラメータの資料フォルダ指定は `world` のみ。
設計: docs/design/architecture.md「コンポーネント図（主要コンテナごと）」
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
    swagger_ui_default_parameters,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from sherpa import auth, store, worlds
from sherpa.update_wait import UpdateWaiting as _UpdateWaiting
from sherpa.ext import common as ext_common, middleware as ext_middleware
# テストが `api.scope_mod` を属性参照するため import を維持する
from sherpa import scope as scope_mod  # noqa: F401
from sherpa.deps import (  # noqa: F401
    _browse_roots,
    _ensure_initial_admin,
    _remove_codex_session_dir,
    _require_world,
    _validate_new_password,
    ensure_workspace,
)
from sherpa.routers import (
    admin_users,
    audit_usage,
    chat,
    conversations,
    connectivity_admin,
    external_review,
    chat_plugins,
    feedback_admin,
    folder_check,
    impact, ingest_run_mark,
    improvement_log, path_rules_admin,
    shares,
    system,
    workspace,
)
from sherpa.routers import auth as auth_routes, documents as documents_routes
from sherpa.routers.extras import base as extras_base
from sherpa.routers.world_admin import base as world_admin_base
# 既存テストが `sherpa.api` 属性参照で取るため再エクスポートする
from sherpa.routers.shares import conversation_share_create  # noqa: F401
from sherpa.routers.workspace import (  # noqa: F401
    _WORKSPACE_ALLOWED_EXT,
    _WORKSPACE_SEARCHABLE_EXT,
    _safe_workspace_filename,
    workspace_file_download,
)
# 同上（`ChatReq`・`_persist_turn_crash` をテストが `sherpa.api` 経由で参照する）
from sherpa.routers.chat import ChatReq  # noqa: F401
from sherpa.chat_run import _persist_turn_crash  # noqa: F401
from sherpa.lifespan import lifespan

# `_require_world` は `tests/integration/test_worlds_admin.py` が `sherpa.api` から import するため再エクスポートする

_TAGS_METADATA = [
    {"name": "認証", "description": "ログイン・ログアウト・現在ユーザー取得。"},
    {"name": "管理者:ユーザー管理", "description": "ユーザーの作成・一覧・無効化・role変更・パスワード再設定（管理者のみ）。"},
    {"name": "管理者:監査ログ", "description": "監査ログの閲覧とhash-chain整合性検証（管理者のみ）。"},
    {"name": "管理者:利用統計", "description": "会話・メッセージから集計する利用統計（ヒアリング候補の発見・管理者のみ）。"},
    {"name": "運営掲示板", "description": "トップ画面のお知らせ（メンテナンス・活用事例・お知らせ）の閲覧・投稿・編集・削除。"},
    {"name": "会話共有", "description": "会話の共有リンク発行・受領・取消。"},
    {"name": "個人ワークスペース", "description": "個人ファイルのアップロード・一覧・削除・grep検索（共有KBには索引化しない）。"},
    {"name": "範囲", "description": "検索・分析対象をフォルダ単位で絞り込むスコープツリー。"},
    {"name": "チャット", "description": "チャットのターンの開始・SSE での受け取り・停止。"},
    {"name": "設定", "description": "AIプロバイダ・モデル・system_prompt等の設定取得/更新/接続テスト。"},
    {"name": "会話管理", "description": "会話履歴の一覧・取得・削除・ピン留め・改名。"},
    {"name": "文書", "description": "文書台帳の参照と原本ダウンロード。"},
    {"name": "資料フォルダ(World)管理", "description": "登録ディレクトリ（world）の登録・状態確認・差分・再取込・削除、フォルダ選択。"},
    {"name": "システム", "description": "ヘルスチェック・ルート・静的UI配信。"},
    {"name": "管理者:外部APIキー", "description": "外部連携 API（/ext/v1）のキー発行・一覧・失効（管理者のみ）。"},
]

app = FastAPI(
    title="Slouch MVP",
    description="社内文書向け Agentic RAG 基盤。取り込み→抽出→ナレッジグラフ→影響分析／チャット／トラブルシュートまでを提供するAPI。",
    openapi_tags=_TAGS_METADATA,
    lifespan=lifespan,
    # /docs（Swagger UI）は web/vendor/ 同梱資産だけで配信する自前ルート（外部ネットワーク参照なし・下記2関数）。
    # ルート表の定義順を保つため `FastAPI()` 直後に置く。ReDoc は提供しない
    docs_url=None,
    redoc_url=None,
)


@app.get("/docs", include_in_schema=False)
async def swagger_ui_html() -> HTMLResponse:
    return get_swagger_ui_html(
        openapi_url=app.openapi_url,
        title=f"{app.title} - Swagger UI",
        oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
        swagger_js_url="/ui/vendor/swagger-ui-bundle.js",
        swagger_css_url="/ui/vendor/swagger-ui.css",
        swagger_favicon_url="/ui/vendor/swagger-ui-favicon.png",
        # validatorUrl は外部への問い合わせ先＝閉域LANでは到達できない
        swagger_ui_parameters={**swagger_ui_default_parameters, "validatorUrl": None},
    )


@app.get(app.swagger_ui_oauth2_redirect_url, include_in_schema=False)
async def swagger_ui_redirect() -> HTMLResponse:
    return get_swagger_ui_oauth2_redirect_html()


# 外部連携 API（/ext/v1）。`sherpa.ext` は `sherpa.api` を import しない（循環回避）
app.include_router(ext_common.router)
# /ext/v1/* の全応答へ X-Request-Id を付与し、認証成功後の終了経路を1リクエスト=1行で監査する（生 ASGI ミドルウェア）
app.add_middleware(ext_middleware.ExtRequestMiddleware)


@app.exception_handler(_UpdateWaiting)
async def _update_waiting(request: Request, exc: _UpdateWaiting) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)}, headers={"Retry-After": "5"})


@app.exception_handler(worlds.WorldRegistryError)
async def _world_registry_unavailable(request: Request, exc: worlds.WorldRegistryError) -> JSONResponse:
    """資料フォルダの登録の表へ到達できない（DB の障害）を 503 にする。守ること: ログに接続先・例外の文を出さない。"""
    logging.getLogger("sherpa").warning("資料フォルダの登録の表へ到達できませんでした: %s %s",
                                        request.url.path, type(exc.__cause__).__name__)
    return JSONResponse(status_code=503,
                        content={"detail": "資料フォルダの参照先を確認できませんでした（一時的な障害の可能性があります）"})


@app.exception_handler(RequestValidationError)
async def _invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """入力の形の誤りを 422 にする。守ること: 鍵を受け取る AI 接続先の経路では、入力値を応答に戻さない。"""
    if "/admin/ai" not in request.url.path:
        return await request_validation_exception_handler(request, exc)
    # loc の 3 つ目以降には、入力した辞書のキーが入る
    detail = [{"type": e["type"], "loc": list(e["loc"][:2]), "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


# 前段のヘッダーの形（`SHERPA_AUTH_MODE=front_header`）では登録しない経路（自前のログイン・利用者の管理・会話の共有リンク）
_FRONT_HEADER_SKIPPED_ROUTERS = (auth_routes.auth_router, admin_users.router, shares.router)

# ルート表 golden の定義順を保つため、この並びのまま登録する
for _router in (
    auth_routes.auth_router,
    admin_users.router,
    audit_usage.audit_usage_router,
    improvement_log.improvement_log_router,
    external_review.router,
    chat_plugins.router,
    feedback_admin.feedback_admin_router,
    connectivity_admin.connectivity_admin_router, path_rules_admin.path_rules_admin_router,
    shares.router,
    workspace.router,
    impact.impact_router,
    chat.chat_router,
    system.settings_router,
    conversations.router,
    documents_routes.download_router,
    world_admin_base.ingest_preview_router,
    folder_check.router,
    documents_routes.documents_router,
    world_admin_base.worlds_router,
    world_admin_base.ingest_runs_router, ingest_run_mark.router,
    system.healthz_router,
    extras_base.extras_router,
):
    if auth.front_header_mode() and any(_router is r for r in _FRONT_HEADER_SKIPPED_ROUTERS):
        continue
    app.include_router(_router)


from sherpa.module_entrance import install as _install_entrance

_install_entrance(__name__, "sherpa.startup", {
    "_log": "common",
    "_env_int_in_range": "common",
    "_USERS_DIR": "common",
    "_auth_startup_audited": "auth_boot",
    "_auth_bootstrap_on_startup": "auth_boot",
    "_purge_personal_keys_if_disabled_on_startup": "auth_boot",
    "_under_fixtures": "checks",
    "_warn_fixtures": "checks",
    "_warn_test_db_isolated": "checks",
    "_warn_codex_sandbox_disabled": "checks",
    "_check_auth_mode": "checks",
    "_check_pg_config": "checks",
    "_warn_default_admin_password": "checks",
    "_warn_change_me_placeholders": "checks",
    "_warn_auth_disabled_in_production": "checks",
    "_warn_multi_worker_chat_turns": "checks",
    "_warn_browse_roots_missing": "checks",
    "_warn_mcp_window_unreachable": "checks",
    "_warn_answer_worker_missing": "checks",
    "_SEED_ENV_KEYS": "env_seed",
    "_SEED_SECRET_KEYS": "env_seed",
    "_CREDENTIAL_SEED_MARKER_KEY": "env_seed",
    "_CREDENTIAL_SEED_VERSION": "env_seed",
    "_seed_settings_from_env": "env_seed",
    "_seeded_key_target": "env_seed",
    "_key_seed_switches_embed": "env_seed",
    "_env_explicit_endpoint_mismatches": "env_seed",
    "_last_key_seed_hold": "env_seed",
    "_last_embed_switch_hold": "env_seed",
    "_OLLAMA_URL_SEED_MARKER_KEY": "env_seed",
    "_OLLAMA_URL_SEED_VERSION": "env_seed",
    "_seed_ollama_url_from_env": "env_seed",
    "_OPENAI_ENDPOINT_SEED_MARKER_KEY": "env_seed",
    "_OPENAI_ENDPOINT_SEED_VERSION": "env_seed",
    "_openai_endpoint_seed_candidate": "env_seed",
    "_seed_openai_endpoint_from_env": "env_seed",
    "_VLM_OLLAMA_URL_SEED_MARKER_KEY": "env_seed",
    "_VLM_OLLAMA_URL_SEED_VERSION": "env_seed",
    "_seed_vlm_ollama_url_from_env": "env_seed",
    "_DEPTH_PROFILE_SEED_MARKER_KEY": "env_seed_prefs",
    "_DEPTH_PROFILE_SEED_VERSION": "env_seed_prefs",
    "_seed_depth_profile_from_env": "env_seed_prefs",
    "_SCREEN_SETTINGS_SEED_MARKER_KEY": "env_seed_prefs",
    "_SCREEN_SETTINGS_SEED_VERSION": "env_seed_prefs",
    "_seed_screen_settings_from_env": "env_seed_prefs",
    "_USER_AGENT_SEED_MARKER_KEY": "env_seed_prefs",
    "_USER_AGENT_SEED_VERSION": "env_seed_prefs",
    "_seed_user_agent_from_env": "env_seed_prefs",
    "_reconcile_orphans": "maintenance",
    "_sweep_expired_workspace": "maintenance",
    "_gc_orphan_workspace_files": "maintenance",
    "_sweep_expired_codex_sessions": "maintenance",
    "_sweep_expired_announcements": "maintenance",
    "_run_workspace_maintenance": "maintenance",
    "_sweep_expired_on_startup": "maintenance",
    "WORKSPACE_MAINTENANCE_INTERVAL_SEC": "maintenance",
    "_start_workspace_maintenance_loop": "maintenance",
    "_backfill_turn_metrics_on_startup": "maintenance",
})
del _install_entrance


# ===== 画面: web/ を /ui で配信し、/ は /ui へ =====
_WEB = Path(__file__).resolve().parents[1] / "web"


class _CachedStaticFiles(StaticFiles):
    """`/ui` 配信に Cache-Control を付与する。html/css/js は毎回サーバへ再検証させ（`no-cache`）、フォント（woff2）は長期キャッシュ可。"""
    async def get_response(self, path, scope):
        if Path(path).name.casefold() == "integrations.html":
            from starlette.concurrency import run_in_threadpool
            from sherpa.ext import auth as ext_auth
            await run_in_threadpool(ext_auth.require_integration_session, Request(scope))
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return await super().get_response(path, scope)

    def file_response(self, full_path, stat_result, scope, status_code=200):
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = ("public, max-age=31536000, immutable"
                                         if str(full_path).endswith(".woff2") else "no-cache")
        return resp


class _ManualSrcStaticFiles(_CachedStaticFiles):
    """docs/manual/*.md と manifest.json だけを読み取り専用配信する。

    トップレベルの拡張子 .md（README.md を除く）または manifest.json のみ許可し、それ以外は 404（サブパスも `/` を含む時点で弾く）。
    """
    _ALLOWED_JSON = {"manifest.json"}

    def _allowed(self, path: str) -> bool:
        rel = path.strip("/")
        if not rel or "/" in rel:
            return False
        if rel in self._ALLOWED_JSON:
            return True
        return rel.lower().endswith(".md") and rel.lower() != "readme.md"

    async def get_response(self, path, scope):
        if not self._allowed(path):
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


from sherpa.publication import api as publication_api, middleware as publication_middleware

app.include_router(publication_api.router)
app.add_middleware(publication_middleware.PublicationMiddleware)
app.include_router(system.root_router)


if _WEB.is_dir():
    # 使い方（manual.html）が参照する画面キャプチャを読み取り専用で配信する（実体は web/ の外の docs/manual/images/）。`/ui` の総取りより先に登録する
    _MANUAL_IMAGES = Path(__file__).resolve().parents[1] / "docs" / "manual" / "images"
    if _MANUAL_IMAGES.is_dir():
        app.mount("/ui/manual-images",
                  _CachedStaticFiles(directory=str(_MANUAL_IMAGES)), name="manual-images")
    # 正本 docs/manual/*.md を manual.js がレンダリングするための読み取り専用配信（_ManualSrcStaticFiles）
    _MANUAL_SRC = Path(__file__).resolve().parents[1] / "docs" / "manual"
    if _MANUAL_SRC.is_dir():
        app.mount("/ui/manual-src",
                  _ManualSrcStaticFiles(directory=str(_MANUAL_SRC)), name="manual-src")
    app.mount("/ui", _CachedStaticFiles(directory=str(_WEB), html=True), name="ui")
