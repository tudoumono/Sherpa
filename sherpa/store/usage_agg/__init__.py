"""利用統計（admin 専用）の集計の部品。メッセージ本文・会話タイトルは SELECT しない（件数・日時・種別のみ）。
使う側は下位モジュールを import して属性で読む（`from sherpa.store.usage_agg import summary`）。
`sherpa.store` は集計の名前の一部（`usage_stats`・`UsagePeriodError` など）を同じ名前で出し直す。
設計: docs/design/usage.md「管理画面が読む `GET /admin/usage/stats`」
"""

__all__ = ["answer_sql", "base", "export", "quality", "round_sql", "summary", "turn_sql", "vocab"]
