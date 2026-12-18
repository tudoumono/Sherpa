"""監査の行を、時刻を指定して足す試験の補助。

本体の `sherpa.store._audit_insert`（advisory lock・直前の行のハッシュ・行のハッシュ・先頭の行の更新）をそのまま通し、
INSERT の文にだけ `created_at` を足す。書いた後に `created_at` を書き換えないので、監査のハッシュのつながりは保たれる。
`sherpa` はモジュールの読み込み時に import しない。
"""
from __future__ import annotations

from datetime import datetime

_INSERT_HEAD = "INSERT INTO audit_log ("


class _AtConn:
    """`_audit_insert` に渡す接続。監査の行の INSERT にだけ `created_at` を足し、ほかはそのまま通す。"""

    def __init__(self, conn, at: datetime):
        self._conn, self._at, self.rewritten = conn, at, 0

    def execute(self, sql, params=None, **kw):
        if isinstance(sql, str) and sql.lstrip().startswith(_INSERT_HEAD):
            sql = sql.replace(_INSERT_HEAD, _INSERT_HEAD + "created_at, ", 1).replace("VALUES (", "VALUES (%s,", 1)
            params = (self._at, *params)
            self.rewritten += 1
        return self._conn.execute(sql, params, **kw)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def audit_at(at: datetime, actor, action, resource_type, resource_id=None, detail=None, **kw) -> None:
    """`store.audit` と同じ 1 行を、作成時刻 `at` で書く。"""
    from sherpa import store
    store._ensure()
    with store._connect() as c:
        conn = _AtConn(c, at)
        store._audit_insert(conn, actor, action, resource_type, resource_id, detail, **kw)
        if conn.rewritten != 1:
            raise RuntimeError(f"監査の行の INSERT に作成時刻を足せませんでした（{conn.rewritten} 件）")
