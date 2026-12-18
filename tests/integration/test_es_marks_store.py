"""ES の部分更新の控え（`store.es_marks`）の読み書きの実 DB 検証。DB が無ければ SKIP。名前は架空。"""
from __future__ import annotations

import pytest

from sherpa.store import es_marks
from sherpa.store.es_marks import DocMark
from tests._replace_row import row_for

W = "es-marks-store"


@pytest.fixture
def row():
    try:
        r = row_for(W)
    except Exception as e:
        pytest.skip(f"DB 未接続: {type(e).__name__}")
    yield r
    from sherpa.store import db
    with db._connect() as c:
        es_marks.drop_world_in(c, W)
        c.execute("DELETE FROM ingest_replacements WHERE kb_id=%s AND world=%s", (db._KB_ID, W))


def test_marks_follow_the_published_index(row):
    a, b = DocMark("m1", True, None), DocMark("m2", False, "empty_text")
    assert es_marks.read(W, row=row) is None
    es_marks.write_all(W, "idx-1", {"a.md": a, "b.md": b}, row=row)
    assert es_marks.read(W, row=row) == es_marks.MarkSet("idx-1", 0, {"a.md": a, "b.md": b})
    es_marks.note_failure(W, "idx-1", row=row)
    es_marks.note_failure(W, "other", row=row)                     # 控えの索引でなければ数えない
    assert es_marks.read(W, row=row).failures == 1
    assert es_marks.write_changed(W, "other", "idx-2", {}, ["a.md"], reset_failures=True, row=row) is False
    c = DocMark("m3", True, None)
    assert es_marks.write_changed(W, "idx-1", "idx-2", {"c.md": c}, ["a.md"], reset_failures=True, row=row) is True
    assert es_marks.read(W, row=row) == es_marks.MarkSet("idx-2", 0, {"b.md": b, "c.md": c})
    from sherpa.store import db
    with db._connect() as conn:
        es_marks.drop_world_in(conn, W)
    assert es_marks.read(W, row=row) is None
