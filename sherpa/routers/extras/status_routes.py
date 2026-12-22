"""ヘルス・通知のエンドポイント（`GET /health/summary`・`GET /admin/health`・`GET /notifications`）。"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, Request

from sherpa import health, notifications
from sherpa.api_models import system

from . import base


@base.extras_router.get("/update-wait", tags=["システム"])
def update_wait_status(request: Request):
    """更新待機中かを返す。処理件数と経過時間は管理者だけに返す。"""
    from sherpa import update_wait
    user = base._current_user(request)
    return update_wait.status(user.get("role") == "admin")


@base.extras_router.get("/health/summary", tags=["システム"], response_model=system.HealthSummaryResponse)
def health_summary(request: Request):
    """バックエンド健全性のサマリを返す（全画面の状態ドット用・ログイン必須）。Postgres 停止時にも例外にならず down を返す（未ログインは 401）。"""
    try:
        base._current_user(request)
    except HTTPException:
        raise
    except Exception:
        return {"status": "down",
                "checked_at": datetime.now(timezone.utc).isoformat()}
    return health.summary()


@base.extras_router.get("/admin/health", tags=["システム"])
def admin_health(request: Request, refresh: bool = False):
    """コンポーネント別の健全性詳細を返す（システム状態画面用・admin 専用）。
    認証 DB に到達できないときは詳細（DSN 等）を返さず 503 のみ返す。AI（回答の AI・Codex・埋め込み）は、システムの設定で用途ごとが使う接続先・モデル・キーを軽く確認した結果（AI へは送らない）、登録 world への ES/グラフの 1 件読みも含む（結果は利用者ごとに 60 秒キャッシュされ、「再チェック」は `force=True` で最新化する）。
    """
    try:
        u = base._require_admin(base._current_user(request))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            503,
            "認証データベース（PostgreSQL）に到達できないため、詳細を取得できません。"
            "make up でストアの復旧を確認してください。",
        )
    return health.admin_snapshot(u["uid"], force=refresh)


@base.extras_router.get("/notifications", tags=["システム"])
def notifications_list(request: Request):
    """非同期処理の完了/要対応の通知を返す（ホーム画面「通知」区画用・ログイン必須）。
    誰でも取り込み run の完了/失敗が見える。admin はさらに OCR の読み取りの一部失敗も見える。自分が所有する共有の期限が 7 日以内に来る場合は本人にだけ見える。既読管理はせず、毎回現在の状態から組み立てる。
    """
    u = base._current_user(request)
    return {"notifications": notifications.list_notifications(is_admin=u.get("role") == "admin", uid=u["uid"])}


@base.extras_router.get("/admin/log-status", tags=["管理者:全体設定"])
def admin_log_status(request: Request):
    """管理対象ログの容量と保存状況を返す。"""
    from sherpa import log_maintenance, log_setup, store

    base._require_admin(base._current_user(request))
    try:
        return log_maintenance.status(log_setup.run_dir(), store.get_system_settings())
    except OSError as exc:
        raise HTTPException(503, "ログの保存状況を取得できません。") from exc
