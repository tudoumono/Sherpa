"""初回の取り込みで、1 件あたりの手間が資料の件数に比例して増えない（全体が件数の二乗にならない）こと。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from sherpa import corpus_docs, json_io, worlds
from sherpa.ingest.derived import conv_cache

_HASH, _SIG, _EXT = "sha256:x", "sig", ".xlsx"


def test_archive_manifest_is_read_once_per_listing(monkeypatch, tmp_path):
    manifest = tmp_path / "archives.json"
    names = [f"d/{i:03}.zip" for i in range(30)]
    summaries = {n: {"status": "ok", "extracted_count": i} for i, n in enumerate(names[:-1])}   # 最後の 1 件は展開待ち
    manifest.write_text(json.dumps(summaries), encoding="utf-8")
    monkeypatch.setattr(worlds, "archive_manifest_path", lambda w: manifest)
    monkeypatch.setattr(worlds, "derived_dir", lambda w: tmp_path / "derived")
    monkeypatch.setattr(worlds, "archives_dir", lambda w: tmp_path / "archives")
    expected = [corpus_docs._archive_row(n, "w") for n in names]
    reads = []
    real = json_io.read_json

    def counting(path, *a, **kw):
        if Path(path) == manifest:
            reads.append(path)
        return real(path, *a, **kw)

    monkeypatch.setattr(json_io, "read_json", counting)
    files = [(tmp_path / n, n) for n in names]

    def listing():
        return list(corpus_docs._iter_world_documents("w", root=tmp_path, files=files))

    assert listing() == expected
    assert len(reads) == 1
    manifest.write_text("{}", encoding="utf-8")          # 次の一覧は、更新後のマニフェストを読む
    assert {r["reason"] for r in listing()} == {"archive_pending"}


def _slots(root: Path, count: int, *, broken: int = 0) -> None:
    """同じ内容の写しの枠を `count` 件作る。先頭の `broken` 件は中身が無い古い枠にする。"""
    conn = conv_cache._conv_cache_index_connect(root, create=True)
    with conn:
        conn.executemany("INSERT INTO slots (content_hash, pipeline_sig, source_ext, rel) VALUES (?, ?, ?, ?)",
                         [(_HASH, _SIG, _EXT, f"{i:05}.xlsx") for i in range(count)])
    conn.close()
    for i in range(broken + 1):
        meta_path, content = conv_cache._conv_cache_slot(root, f"{i:05}.xlsx")
        meta_path.write_text(json.dumps({"content_hash": _HASH, "pipeline_sig": _SIG, "source_ext": _EXT,
                                         "rep_delta": {}, "files": []}), encoding="utf-8")
        if i >= broken:
            content.mkdir()


def _lookup_steps(monkeypatch, root: Path) -> int:
    """内容一致の照合 1 回で SQLite が実行した命令の数。"""
    steps = [0]
    real = conv_cache._conv_cache_index_connect

    def connect(cache_root, *, create):
        conn = real(cache_root, create=create)

        def step():
            steps[0] += 1
            return 0
        conn.set_progress_handler(step, 1)
        return conn

    with monkeypatch.context() as m:
        m.setattr(conv_cache, "_conv_cache_index_connect", connect)
        assert conv_cache._conv_cache_content_lookup(root, _HASH, _SIG, _EXT)[2] == "00000.xlsx"
    return steps[0]


def test_content_lookup_cost_does_not_grow_with_copies(monkeypatch, tmp_path):
    few, many = tmp_path / "few", tmp_path / "many"
    _slots(few, 5)
    _slots(many, 2000)
    assert _lookup_steps(monkeypatch, many) <= _lookup_steps(monkeypatch, few) * 2


@pytest.mark.parametrize("broken", [1, 3])
def test_content_lookup_still_drops_stale_rows_before_the_hit(tmp_path, broken):
    _slots(tmp_path, 10, broken=broken)
    assert conv_cache._conv_cache_content_lookup(tmp_path, _HASH, _SIG, _EXT)[2] == f"{broken:05}.xlsx"
    conn = conv_cache._conv_cache_index_connect(tmp_path, create=False)
    left = [r for (r,) in conn.execute("SELECT rel FROM slots ORDER BY rel")]
    conn.close()
    assert left == [f"{i:05}.xlsx" for i in range(broken, 10)]
