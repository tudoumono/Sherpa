"""ES の部分更新の控え（`es_mark_sets`・`es_doc_marks`）の読み書きの窓口。
控えは「公開中の物理索引の名前」と結び付き、その索引に入っている文書ごとの「ES に入れる中身の印」を持つ。
表の作成は `store/schema_ingest.py`（`db._SCHEMA` に展開される）が持つ。
設計: docs/design/rag.md「ES の部分更新」・docs/design/data.md「PostgreSQL（主な表と役割）」
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from . import replace_rows as _replace_rows
from .db import _KB_ID, _connect, _ensure
from .replace_rows import ReplaceRow


class DocMark(NamedTuple):
    """1 文書の控え。`mark` は ES に入れる中身の印、`indexed` は断片を作ったか、`degraded` は粗い区切りへ退避・外した理由。"""
    mark: str
    indexed: bool
    degraded: str | None


@dataclass(frozen=True)
class MarkSet:
    """資料フォルダの控え。`index_name` は控えが表す物理索引、`failures` は部分更新が続けて失敗した回数。"""
    index_name: str
    failures: int
    docs: dict


def read(world: str, *, row: ReplaceRow) -> MarkSet | None:
    """資料フォルダの控え。無ければ None（試験の手元の行も None）。"""
    if row._offline is not None:
        return None
    _ensure()
    with _connect() as c:
        head = c.execute("SELECT index_name, partial_failures FROM es_mark_sets WHERE kb_id=%s AND world=%s",
                         (_KB_ID, world)).fetchone()
        if head is None:
            return None
        rows = c.execute("SELECT rel, mark, indexed, degraded FROM es_doc_marks WHERE kb_id=%s AND world=%s",
                         (_KB_ID, world)).fetchall()
    return MarkSet(head["index_name"], int(head["partial_failures"] or 0),
                   {r["rel"]: DocMark(r["mark"], bool(r["indexed"]), r["degraded"]) for r in rows})


def _insert(conn, world: str, docs: dict) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO es_doc_marks (kb_id, world, rel, mark, indexed, degraded) VALUES (%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (kb_id, world, rel) DO UPDATE SET mark=EXCLUDED.mark, indexed=EXCLUDED.indexed, degraded=EXCLUDED.degraded",
            [(_KB_ID, world, rel, m.mark, m.indexed, m.degraded) for rel, m in docs.items()])


def write_all(world: str, index_name: str, docs: dict, *, row: ReplaceRow) -> None:
    """全体の作り直しで公開した索引 `index_name` の控えを丸ごと書き、続けて失敗した回数を 0 にする（1 トランザクション）。
    守ること: 行の lock を持たない回は書かない（`RowLockLost`）。
    """
    if row._offline is not None:
        return
    _ensure()
    with _connect() as c:
        _replace_rows.check_held_in(c, row, world)
        c.execute("DELETE FROM es_doc_marks WHERE kb_id=%s AND world=%s", (_KB_ID, world))
        _insert(c, world, docs)
        c.execute("INSERT INTO es_mark_sets (kb_id, world, index_name, partial_failures) VALUES (%s,%s,%s,0) "
                  "ON CONFLICT (kb_id, world) DO UPDATE SET index_name=EXCLUDED.index_name, partial_failures=0, updated_at=now()",
                  (_KB_ID, world, index_name))


def write_changed(world: str, src: str, dst: str, changed: dict, removed, *, reset_failures: bool, row: ReplaceRow) -> bool:
    """控えが `src` を表しているときだけ、`changed` の文書を書き、`removed` の文書を消して、控えを `dst` へ移す（1 トランザクション）。
    `reset_failures` なら続けて失敗した回数を 0 にする。控えが `src` を表していなければ何も書かず False。
    守ること: 行の lock を持たない回は書かない（`RowLockLost`）。
    """
    if row._offline is not None:
        return False
    _ensure()
    with _connect() as c:
        _replace_rows.check_held_in(c, row, world)
        n = c.execute("UPDATE es_mark_sets SET index_name=%s, updated_at=now(), "
                      "partial_failures=CASE WHEN %s THEN 0 ELSE partial_failures END "
                      "WHERE kb_id=%s AND world=%s AND index_name=%s",
                      (dst, reset_failures, _KB_ID, world, src)).rowcount
        if n == 0:
            return False
        gone = sorted(set(removed) - set(changed))
        if gone:
            c.execute("DELETE FROM es_doc_marks WHERE kb_id=%s AND world=%s AND rel=ANY(%s)", (_KB_ID, world, gone))
        _insert(c, world, changed)
    return True


def note_failure(world: str, index_name: str, *, row: ReplaceRow) -> None:
    """控えが `index_name` を表しているとき、部分更新が続けて失敗した回数を 1 つ進める。"""
    if row._offline is not None:
        return
    _ensure()
    with _connect() as c:
        _replace_rows.check_held_in(c, row, world)
        c.execute("UPDATE es_mark_sets SET partial_failures=partial_failures+1, updated_at=now() "
                  "WHERE kb_id=%s AND world=%s AND index_name=%s", (_KB_ID, world, index_name))


def drop_world_in(conn, world: str) -> None:
    """接続 `conn` のトランザクションの中で、資料フォルダの控えを全部消す（資料フォルダの削除と同じトランザクション）。"""
    conn.execute("DELETE FROM es_doc_marks WHERE kb_id=%s AND world=%s", (_KB_ID, world))
    conn.execute("DELETE FROM es_mark_sets WHERE kb_id=%s AND world=%s", (_KB_ID, world))
