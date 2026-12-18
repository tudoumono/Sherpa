"""資料フォルダの行を消すと、ES の部分更新の控え（`es_mark_sets`・`es_doc_marks`）も同じトランザクションで消える。DB が無ければ SKIP。名前は架空。"""
from __future__ import annotations

import pytest

from sherpa import store
from sherpa.store import es_marks
from sherpa.store.es_marks import DocMark
from tests._replace_row import row_for

W = "es-marks-world-delete"


@pytest.fixture
def row(tmp_path):
    try:
        r = row_for(W)
    except Exception as e:
        pytest.skip(f"DB 未接続: {type(e).__name__}")
    store.upsert_world(W, str(tmp_path / "架空の資料フォルダ"))
    yield r
    from sherpa.store import db
    with db._connect() as c:
        es_marks.drop_world_in(c, W)
        c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world=%s", (db._KB_ID, W))
        c.execute("DELETE FROM worlds WHERE kb_id=%s AND world_id=%s", (db._KB_ID, W))


def test_deleting_the_world_row_drops_its_marks(row):
    es_marks.write_all(W, "idx-1", {"a.md": DocMark("m1", True, None)}, row=row)
    assert es_marks.read(W, row=row) is not None
    assert store.delete_world_row(W) is True
    from sherpa.store import db
    with db._connect() as c:
        left = [c.execute(f"SELECT count(*) AS n FROM {t} WHERE kb_id=%s AND world=%s", (db._KB_ID, W)).fetchone()["n"]
                for t in ("es_mark_sets", "es_doc_marks")]
    assert left == [0, 0]
