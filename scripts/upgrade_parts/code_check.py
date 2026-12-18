"""これから起こす版の DB の定義を見る（DB につながない）: 許可していない削除の文・利用明細の削除・区分の無い表。
"""
from __future__ import annotations

import re

from . import common

_USAGE_DELETE = re.compile(r"^(DELETE\s+FROM\s+usage_events\b|TRUNCATE\b[^;]*\busage_events\b|DROP\s+TABLE\b[^;]*\busage_events\b)",
                           re.IGNORECASE)


def load_classes() -> dict | None:
    """表の区分の一覧（無ければ None）。"""
    try:
        from sherpa.store import table_classes
    except ImportError:
        return None
    return dict(table_classes.CLASSES)


def check(rep: common.Report, schema, classes: dict | None) -> None:
    """定義の一覧を見て結果を出す。"""
    from sherpa.store import destructive_ddl
    bad = destructive_ddl.not_allowed(schema)
    rep.put("C-1", common.NG if bad else common.OK, "許可していない削除の文", f"{len(bad)} 個")
    for i, s in enumerate(bad, 1):
        rep.put(f"C-1.{i}", common.NG, "文の頭", s[:80])
    usage = [s for s in destructive_ddl.statements(schema) if _USAGE_DELETE.search(s)]
    rep.put("C-2", common.NG if usage else common.OK, "利用明細の削除", "あり（最初の起動で過去の利用実績が消える）" if usage else "なし")
    if classes is None:
        rep.put("C-3", common.NG, "表の区分", "区分の一覧（sherpa.store.table_classes）がありません")
        return
    from sherpa.store import table_classes
    missing = sorted(table_classes.tables(schema) - set(classes))
    unknown = sorted(t for t, c in classes.items() if c not in ("keep", "rebuildable", "transient"))
    rep.put("C-3", common.NG if missing or unknown else common.OK, "表の区分",
            f"区分の無い表 {len(missing)}・知らない区分 {len(unknown)}" + (f"（{', '.join(missing + unknown)}）" if missing or unknown else ""))
