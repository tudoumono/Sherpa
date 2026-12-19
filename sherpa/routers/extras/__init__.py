"""システム系の追加エンドポイントの部品（ヘルス・運営掲示板・全体設定・外部 API キー）。ルーターは `base.extras_router` の 1 つ。
`sherpa.api` が `sherpa.routers.system` の `healthz_router` の直後・`root_router` の前に 1 回だけ include する。
`sherpa.api` を import しない。
設計: docs/design/settings.md「管理画面（システム管理）の設定」
"""
from __future__ import annotations

# ルートの登録（import の副作用）。順序はルート表と OpenAPI の並びを決める
from . import base, status_routes, announcements, settings_view, settings_check, settings, probes, ext_keys, ext_key_changes, ai_registry  # noqa: F401,I001

__all__ = ["announcements", "base", "ext_key_changes", "ext_keys", "probes", "settings", "settings_check", "settings_view", "status_routes"]
