"""資料フォルダ（world）の管理のエンドポイントの部品。ルーターは `base` の 3 つ:
- `ingest_preview_router`: 取り込みのプレビュー
- `worlds_router`: 資料フォルダの登録・一覧・状態・差分・付け替え・再取り込み・削除と、フォルダ選択
- `ingest_runs_router`: 取り込みの依頼と記録
`sherpa.api` が元の位置にそれぞれ include する。`sherpa.api` を import しない。
設計: docs/design/scope.md「資料フォルダの登録・解決・付け替え（registry）」
"""
from __future__ import annotations

# ルートの登録（import の副作用）。順序はルート表と OpenAPI の並びを決める
from . import (  # noqa: F401,I001
    base, models, preview, listing, run_summary, dispatch, status, registry, resolve_routes, change, ingest_runs)

__all__ = ["base", "change", "dispatch", "ingest_runs", "listing", "models", "preview", "registry", "resolve_routes",
           "run_summary", "status"]
