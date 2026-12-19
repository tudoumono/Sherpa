from __future__ import annotations

import json

from mock_settings import (
    SETTINGS_RESP,
    SYSTEM_SETTINGS_VIEW,
)
from mock_usage import (
    _HEALTH_COMPONENTS_DEFAULT,
    USAGE_STATS_DEFAULT,
)
from mock_users import (
    ANNOUNCEMENTS,
    USER_ADMIN,
    USERS,
    WORKSPACE_FILES,
)
from mock_worlds import (
    WORLD_OPTIONS_RESP,
)


def _new_records():
    return {
        "turn_starts": [],
        "turn_stream_urls": [],
        "turn_stops": [],
        "settings_put": [],
        "admin_health": [],
        "admin_usage_stats": [],
        "admin_usage_export": [],
        "world_diff": [],
        "world_register": [],
        "world_refresh": [],
        "resolve_settings_put": [],
        "path_rules_get": [],
        "path_rules_put": [],
        "build_marks_put": [],
        "auth_login": [],
        "auth_logout": [],
        "share_create": [],
        "share_extend": [],
        "users_suggest": [],
        "admin_users_post": [],
        "admin_users_patch": [],
        "audit_queries": [],
        "audit_exports": [],
        "workspace_uploads": [],
        "workspace_delete": [],
        "workspace_downloads": [],
        "doc_downloads": [],
        "es_search": [],
        "announcement_create": [],
        "announcement_patch": [],
        "admin_settings_put": [],
        # 外部連携 API キー（管理者/利用者）。
        "ext_key_admin_create": [],
        "ext_key_admin_revoke": [],
        "ext_key_self_create": [],
        "ext_key_self_revoke": [],
        "admin_openai_endpoint_test": [],
        "admin_ollama_test": [],
    }


class MockState:
    def __init__(self, *, auth_status, user, login_status, health_components, usage_stats, system_settings,
                 settings, stream_events, extra_users, tools_availability, notifications, world_options, path_rules):
        self.auth_status = auth_status
        self.login_status = login_status
        self.stream_events = stream_events
        self.current_user = user or USER_ADMIN
        # GET /admin/users の既定2件（admin/sato）に加え、呼び出し元が `extra_users=` で行を追加
        # できる（例: pending 状態のユーザーなど、既定の POST/PATCH mock 経路では作れない状態を
        # 直接テストするため）。他の `xxx=` override と同じ流儀＝深いコピーで USERS 定数から切り離す。
        self.users = [dict(u) for u in USERS] + [dict(u) for u in (extra_users or [])]
        self.workspace_files = [dict(f) for f in WORKSPACE_FILES]
        self.announcements = [dict(a) for a in ANNOUNCEMENTS]
        # NOTIFY-1: GET /notifications の既定応答（既定は空＝home UI の既存テストへ影響させない・
        # 呼び出し元は `notifications=[...]` で通知の表示/操作を個別に検証できる）。
        self.notifications_resp = [dict(n) for n in (notifications or [])]
        # S1: GET /admin/settings の既定応答（呼び出し元が `system_settings=` で上書き可・
        # 「既に configured 済みの値がある」状態を模すテスト用）。
        # PUT /admin/settings は system_settings_resp を in-place 更新する（`.clear()`/`.update()`）
        # ため、ここで深いコピーせずモジュール定数 `SYSTEM_SETTINGS_VIEW` を直接参照すると、1テストの
        # PUT がそのままモジュール定数を書き換えてしまい、他テスト（`install_api_mocks(page)` を
        # `system_settings=` 省略で呼ぶ全テスト）まで汚染する。`settings_resp`（直下）と同じ流儀＝
        # 深いコピーで切り離す。
        self.system_settings_resp = json.loads(json.dumps(
            system_settings if system_settings is not None else SYSTEM_SETTINGS_VIEW))
        # GET /settings の既定応答（呼び出し元が `settings=` で丸ごと上書き可）。
        # PUT /settings がこの dict をその場で更新する（保存→再読込の往復を検証するため・RV 是正）ため、
        # 呼び出し元が渡した dict／モジュール定数 `SETTINGS_RESP` をそのまま参照すると、この install_api_mocks
        # 呼び出し（1テスト）の変更が他テスト・モジュール定数まで汚染してしまう。深いコピーで切り離す。
        self.settings_resp = json.loads(json.dumps(settings if settings is not None else SETTINGS_RESP))
        # 初期構成の既定（2026-09-19 RV是正 #4）: GET /world-options の既定応答（呼び出し元が
        # `world_options={"worlds": [], "labels": {}}` で資料フォルダ未登録を模せる）。
        self.world_options_resp = json.loads(json.dumps(
            world_options if world_options is not None else WORLD_OPTIONS_RESP))
        # UI フィードバック4: GET /admin/health の既定応答（呼び出し元が `health_components=` で上書き可）。
        self.health_components_resp = health_components if health_components is not None else _HEALTH_COMPONENTS_DEFAULT
        # バッチ3: GET /admin/usage/stats の既定応答（呼び出し元が `usage_stats=` で丸ごと上書き可・
        # 空データ描画確認は `usage_stats={}`（totals/daily/users 等が無い状態）で呼ぶ）。
        self.usage_stats_resp = usage_stats if usage_stats is not None else USAGE_STATS_DEFAULT
        # SC-6e: GET /chat/tools-availability の既定応答（呼び出し元が `tools_availability=`
        # で不達を模せる・既定は3経路とも到達可＝既存 e2e の「全チップ表示」前提を崩さない）。
        self.tools_availability_resp = tools_availability if tools_availability is not None else {
            "grep": True, "fulltext": True, "graph": True}
        self.path_rules_saved: list = [dict(r) for r in (path_rules or [])]      # PUT /admin/path-rules で置き換わる（優先と除外）
        self.build_marks_saved: list = []
        self.records = _new_records()
        # 発行済み API キーの簡易台帳（プレーンキーは発行応答にだけ含め、ここには保持しない）。
        # `owner_uid=None`＝admin 発行（従来どおり誰でも使えるシステムキー）・非 None＝利用者自己発行。
        self.ext_keys_store: list = []
