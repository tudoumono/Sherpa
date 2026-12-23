"""移行で消えた台帳と、コピー後に日時だけが変わった原本の切り分け。"""
import hashlib
from contextlib import nullcontext

from scripts.migration.check_publication import compare
from sherpa import migration_check as m


def test_markdown_changed_missing_and_unrelated(tmp_path, monkeypatch):
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path.resolve()))
    folder = tmp_path / "sample/md"
    folder.mkdir(parents=True)
    doc = folder / "example.pdf.md"
    docs = [{"name": "example.pdf", "md_path": "stored"}, {"name": "other", "md_path": None}]
    assert m._markdown("sample", docs)[0] == m.FAILED
    doc.write_text("example")
    old = m._markdown("sample", docs)
    assert old[:2] == [m.OK, 1]
    doc.write_text("example2")
    assert compare({"sample": {"md": old}}, {"sample": {"md": m._markdown("sample", docs)}})
    assert compare({}, {"sample": {"md": old}}) == [("sample", "md")]


def test_deleted_hash_is_not_empty_result_and_graph_survives_index_error(monkeypatch):
    slot = {"slot": "A", "id": "release", "status": "ready", "sig": "abc"}
    monkeypatch.setattr(m.state, "read", lambda w: {"live": slot})
    monkeypatch.setattr(m.binding, "bind", lambda w, s: nullcontext())
    monkeypatch.setattr(m.state, "files", lambda w, s: {"one": [1, 2, 3]})
    monkeypatch.setattr(m.store, "get_world", lambda w: {"last_sig": "", "last_manifest": {}})
    monkeypatch.setattr(m.replace_rows, "unfinished_state", lambda w: None)
    monkeypatch.setattr(m.replace_rows, "shown_ingest_no", lambda w: 17)
    monkeypatch.setattr(m.store, "list_documents", lambda w: [])
    monkeypatch.setattr(m.indices, "_index_meta_read", lambda *a, **kw: (None, True))
    monkeypatch.setattr(m.source_guard, "_marks_value", lambda w: "")
    monkeypatch.setattr(m.world_neo4j_meta, "check_graph_counts", lambda *a, **kw: "era_mismatch")
    report = m.inspect_world("sample")
    for key in ("取り込み記録", "資料台帳", "原本ハッシュ", "読み取り条件", "Neo4j"):
        assert report[key][0] == m.FAILED
    assert report["原本の内容と状態"][0] == report["Elasticsearch"][0] == m.UNKNOWN
    assert report["台帳の公開番号"] == [m.OK, 17]


def test_same_bytes_after_copy_and_later_additions(monkeypatch, capsys):
    h = hashlib.sha256(b"abc").hexdigest()
    monkeypatch.setattr(m.resolve_settings, "signature_of", lambda w: "")
    slot = {"sig": m.manifest.source_scan._sig([("one", 1, 2, 3)], ""), "access": "old"}
    monkeypatch.setattr(m.state, "files", lambda w, s: {"one": [1, 2, 3, h]})
    current = {"one": [4, 5, 3, h]}

    def scan(world, *, hash_only):
        assert set(hash_only) == {"one"}
        return "after", current, "new"

    monkeypatch.setattr(m.manifest, "scan", scan)
    assert m._originals("sample", slot, {})[0] == "要再照合"
    assert m._originals("sample", dict(slot, sig="broken"), {})[0] == m.FAILED
    current["new"] = current["one"]
    assert m._originals("sample", slot, {})[:2] == ["要再照合", 1]
    assert "追加 1" in capsys.readouterr().err


def test_index_requires_matching_count_and_signature(monkeypatch):
    meta = {"content_sig": "complete", "doc_count": 2}
    monkeypatch.setattr(m.indices, "_index_meta_read", lambda *a, **kw: (meta, False))
    monkeypatch.setattr(m.indices, "count", lambda w: 2)
    assert m._index("sample", {"sig": "complete"}) == [m.OK, 2]
    assert m._index("sample", {"sig": "mismatch"})[0] == m.FAILED
    meta["doc_count"] = 3
    assert m._index("sample", {"sig": "complete"})[0] == m.FAILED


def test_missing_ledger_row_and_ignored_files(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    monkeypatch.setattr(m.worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(m.store, "list_failed_docs", lambda w: [{"rel": "broken.pdf"}])
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(root / "derived"))
    docs = [{"name": "first.pdf"}]
    previous = {"first.pdf": [], "second.pdf": [], "broken.pdf": [], "binary.bin": [], ".env": []}
    for name in previous:
        (root / name).write_bytes(b"\0" * 50)
    assert m._missing_documents("sample", previous, docs) == 1
    docs.append({"name": "second.pdf"})
    assert m._missing_documents("sample", previous, docs) == 0


def test_pending_graph_and_wrong_publication_id():
    assert m._graph("sample", {"graph_pending": True})[0] == m.FAILED
    live = {"id": "new", "status": "ready", "graph_source": {"id": "old"}}
    assert m._graph("sample", live)[0] == m.FAILED


def test_archive_member_missing_from_ledger(monkeypatch, tmp_path):
    root = tmp_path.resolve() / "input"
    root.mkdir()
    monkeypatch.setattr(m.worlds, "world_dir", lambda w: root)
    monkeypatch.setattr(m.store, "list_failed_docs", lambda w: [])
    monkeypatch.setenv("SHERPA_DERIVED_DIR", str(tmp_path.resolve() / "derived"))
    member = m.worlds.derived_dir("sample") / "archives/bundle.zip/part.txt"
    member.parent.mkdir(parents=True)
    m.worlds.archive_manifest_path("sample").write_text(
        '{"bundle.zip":{"status":"ok","extracted_count":1}}')
    docs = [{"name": "bundle.zip"}]
    assert m._missing_documents("sample", {"bundle.zip": []}, docs) is None
    member.write_text("example")
    assert m._missing_documents("sample", {"bundle.zip": []}, docs) == 1
    docs.append({"name": "bundle.zip/part.txt"})
    assert m._missing_documents("sample", {"bundle.zip": []}, docs) == 0


def test_compare_keeps_slot_hashes_and_graph_counts():
    original = {"公開先": [m.OK, "A", "old"], "原本ハッシュ": [m.OK, 1, "first"],
                "Neo4j": [m.OK, 1, 5, 3], "読み取り条件": [m.OK, "old"]}
    restored = {"公開先": [m.OK, "B", "new"], "原本ハッシュ": [m.OK, 1, "second"],
                "Neo4j": [m.OK, 1, 5, 4], "読み取り条件": [m.FAILED, "記録なし"]}
    assert {key for _, key in compare({"w": restored}, {"w": original})} == set(original)
