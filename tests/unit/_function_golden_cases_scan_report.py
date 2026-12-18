"""`sherpa/corpus_docs.py::scan_report` の出力の固定のケース（境界は一時フォルダの実ファイル）。

資料フォルダと派生の置き場の解決・今 MD 化できる拡張子（環境で変わる）だけを固定し、戻り値の全体と、
ファイルに触る下請けを呼んだ順（包んで記録するだけ）、`sherpa` ロガーの記録を持つ。
"""
from __future__ import annotations

import os

import _function_golden as fg

_CONV = {".docx", ".xlsx", ".pptx", ".pdf", ".png", ".jpg", ".jpeg", ".gif"}
_MAX_BYTES = 2000
_JA = ("これは架空の業務手順書です。毎月末に夜間の処理で締めを行い、在庫の表の区分を更新します。"
       "担当者は結果を確かめ、異常があれば管理者へ連絡してください。申請の項目は氏名、所属、承認日を含みます。")


def _mods():
    from sherpa import corpus_docs, scope_infer, worlds
    from sherpa.ingest import text_kind
    from sherpa.ingest.analyzers import registry
    return corpus_docs, scope_infer, worlds, text_kind, registry


def targets():
    return [_mods()[0]]


def _partial_bytes() -> bytes:
    raw = bytearray((_JA * 2).encode("cp932"))
    raw[10], raw[11] = 0x81, 0xFF
    return bytes(raw)


def _undecodable_bytes() -> bytes:
    body = _JA.encode("euc_jp")
    return b"".join(body[i:i + 14] + b"\xff" for i in range(0, len(body), 14))


def _code(n):
    return "".join(f"value_{i} = compute({i})\n" for i in range(n))


_TEXT = ("The quarterly report describes the shipping process and the review steps in plain words.\n"
         "Each paragraph is written as natural sentences for readers.\n")

_TREE = {
    "sys/_重要度.txt": "高\n",
    "sys/conf/server.key": "secret\n",
    "sys/conf/credentials.xlsx": b"PK\x03\x04",
    "sys/conf/app.json": '{"name": "demo"}\n',
    "sys/src/main.py": _code(3),
    "sys/src/huge.py": _code(120),
    "sys/src/runme": "#!/bin/sh\n" + "echo step\n" * 300,
    "sys/src/tool": "#!/bin/sh\necho ok\n",
    "sys/src/legacy.c": _partial_bytes(),
    "sys/src/bigpart.c": _partial_bytes() * 6,
    "sys/src/garbled.c": _undecodable_bytes(),
    "sys/src/page.html": '<html><form action="x"></form></html>\n',
    "sys/src/plain.html": "<html><body><p>" + _TEXT + "</p></body></html>\n",
    "sys/src/locked.html": "<html></html>\n",
    "sys/src/locked.zzz": "text\n",
    "sys/src/LOCKED": "text\n",
    "sys/doc/guide.md": "# 手順\n本文\n",
    "sys/doc/note.txt": _partial_bytes(),
    "sys/doc/bad.txt": _undecodable_bytes(),
    "sys/doc/table.csv": "a,b\n1,2\n",
    "sys/doc/huge.log": _TEXT * 30,
    "sys/doc/partial.log": _partial_bytes(),
    "sys/doc/bigpart.log": _partial_bytes() * 6,
    "sys/doc/README": _TEXT,
    "sys/doc/blob.bin": b"\x00\x01\x02binary\x00",
    "sys/doc/BLOB": b"\x00\x00\x00\x00",
    "sys/doc/data.xyz": _TEXT,
    "sys/office/a.docx": b"PK",
    "sys/office/b.docx": b"PK",
    "sys/office/c.xlsx": b"PK",
    "sys/office/d.xlsx": b"PK",
    "sys/office/e.pptx": b"PK",
    "sys/office/f.pdf": b"%PDF",
    "sys/office/g.doc": b"\xd0\xcf",
    "sys/office/h.ppt": b"\xd0\xcf",
    "sys/office/i.docx": b"PK",
    "sys/office/j.docx": b"PK",
    "sys/office/~$lock.docx": b"PK",
    "sys/img/a.png": b"\x89PNG",
    "sys/img/b.gif": b"GIF89a",
    "sys/img/c.bmp": b"BM",
    "sys/img/d.jpg": b"\xff\xd8\xff",
    "other/notes.md": "メモ\n",
}
_LOCKED = ("sys/src/locked.html", "sys/src/locked.zzz", "sys/src/LOCKED")
_DERIVED = {
    "sys/office/a.docx.md": "# a\n",
    "sys/office/b.docx.md": "# b\n",
    "sys/office/b.docx.md.meta.json": '{"notes": ["coverage_status=failed"]}',
    "sys/office/c.xlsx.md": "# c\n",
    "sys/office/c.xlsx.md.meta.json": '{"notes": ["legacy_backend=x", "coverage_status=unsupported"]}',
    "sys/office/d.xlsx.md": "# d\n",
    "sys/office/d.xlsx.md.meta.json": '{"notes": ["coverage_status=partial"]}',
    "sys/office/h.ppt.md": "# h\n",
    "sys/office/i.docx.md": "# i\n",
    "sys/office/i.docx.md.meta.json": "{broken",
    "sys/office/j.docx.md": "# j\n",
    "sys/office/j.docx.md.meta.json": '{"notes": ["coverage_status=failed"]}',
    "sys/img/a.png.md": "# a\n",
    "sys/img/d.jpg.md": "# d\n",
    "sys/doc/guide.md.md": "# 使われない\n",
}
_SMALL_TREE = {
    "top/a.md": "# a\n",
    "top/b.dat": _TEXT,
    "top/c.docx": b"PK",
    "top/d.png": b"\x89PNG",
    "top/e.gif": b"GIF89a",
    "top/f.py": _code(2),
}


def _write_tree(root, tree):
    for rel, body in tree.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            path.write_bytes(body)
        else:
            path.write_text(body, encoding="utf-8")


def _build(tmp, tree, derived):
    wd, der = tmp / "world", tmp / "derived"
    wd.mkdir()
    der.mkdir()
    _write_tree(wd, tree)
    _write_tree(der, derived)
    if tree is _TREE:
        os.symlink(wd / "sys/doc/guide.md", wd / "sys/doc/link.md")
        for rel in _LOCKED:
            (wd / rel).chmod(0)
    return wd, der


def _declining_analyzer():
    from sherpa.ingest.analyzers._base import Analyzer, DefResult, RefResult

    class _Decline(Analyzer):
        name = "decline_demo"
        extensions = frozenset({".md", ".dat", ".docx", ".png", ".gif"})

        def accepts(self, rel_path, head_text=""):
            return False

        def collect_defs(self, text, rel_path):
            return DefResult()

        def extract_refs(self, text, rel_path):
            return RefResult()
    return _Decline()


def _run(tree=_TREE, derived=_DERIVED, *, expected=None, unresolved=False, decline=False):
    """`expected`: 走査の前の木から世代の材料を作る関数（(rels, manifest) を返す）。"""
    def case(tmp):
        corpus_docs, si, worlds, text_kind, registry = _mods()
        wd, der = _build(tmp, tree, derived)
        rels, manifest = expected(wd, si) if expected else (None, None)
        calls: list = []
        saved = []

        def patch(obj, name, value):
            saved.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def wrap(obj, name, label):
            original = getattr(obj, name)

            def wrapper(*a, **kw):
                row = [label, [_arg(x) for x in a], {k: str(v) for k, v in kw.items()}]
                calls.append(row)
                try:
                    out = original(*a, **kw)
                except Exception as e:
                    row.append({"raises": type(e).__name__})
                    raise
                row.append(len(out) if label == "read_head" else out)
                return out
            patch(obj, name, wrapper)

        patch(worlds, "world_dir", lambda w: None if unresolved else wd)
        patch(worlds, "derived_md_dir", lambda w: der)
        patch(corpus_docs, "_office_convertible", lambda: set(_CONV))
        patch(text_kind, "MAX_BYTES", _MAX_BYTES)
        patch(registry, "_ANALYZERS", registry._UPSTREAM_ANALYZERS + ((_declining_analyzer(),) if decline else ()))
        for name, label in (("_read_head", "read_head"), ("_text_quality_for", "text_quality"),
                            ("_text_oversize", "oversize"), ("_coverage_notice_status", "notice"),
                            ("_doctype_for_count", "doctype_for_count")):
            wrap(corpus_docs, name, label)
        original_classify = corpus_docs.classify_document

        def classify(rel, ext, read_head, **kw):
            out = original_classify(rel, ext, read_head, **kw)
            calls.append(["classify", [rel, ext], sorted(kw), {k: v for k, v in out.items() if k != "analyzer"}])
            return out
        patch(corpus_docs, "classify_document", classify)
        original_walk = si.safe_files

        def walk(root, **kw):
            calls.append(["safe_files", [str(root)], sorted(kw)])
            return original_walk(root, **kw)
        patch(si, "safe_files", walk)
        try:
            with fg.LogCapture() as logs:
                report = corpus_docs.scan_report("w1", expected_rels=rels, expected_manifest=manifest)
        finally:
            for obj, name, value in reversed(saved):
                setattr(obj, name, value)
        return {"report": report, "calls": calls, "logs": logs}
    return case


def _arg(x):
    if isinstance(x, dict):
        return {k: v for k, v in x.items() if k != "analyzer"}
    return str(x)


def _stat(rp):
    st = rp.stat()
    return [st.st_mtime_ns, st.st_ctime_ns, st.st_size]


def _rels_all(wd, si):
    return frozenset(rel for _, rel in si.safe_files(wd)), None


def _rels_missing_one(wd, si):
    return frozenset(rel for _, rel in si.safe_files(wd) if rel != "sys/doc/guide.md"), None


def _manifest_all(wd, si):
    return None, {rel: _stat(rp) for rp, rel in si.safe_files(wd)}


def _manifest_size_differs(wd, si):
    m = {rel: _stat(rp) for rp, rel in si.safe_files(wd)}
    m["sys/src/main.py"][2] += 1
    return None, m


def _manifest_extra_rel(wd, si):
    m = {rel: _stat(rp) for rp, rel in si.safe_files(wd)}
    m["sys/gone.md"] = [1, 2, 3]
    return None, m


def _both_match(wd, si):
    files = list(si.safe_files(wd))
    return frozenset(rel for _, rel in files), {rel: _stat(rp) for rp, rel in files}


CASES = {
    "full_tree": _run(),
    "full_tree_rels_match": _run(expected=_rels_all),
    "full_tree_rels_missing_one": _run(expected=_rels_missing_one),
    "full_tree_manifest_match": _run(expected=_manifest_all),
    "full_tree_manifest_size_differs": _run(expected=_manifest_size_differs),
    "full_tree_manifest_extra_rel": _run(expected=_manifest_extra_rel),
    "full_tree_rels_and_manifest_match": _run(expected=_both_match),
    "declining_analyzer": _run(_SMALL_TREE, {"top/c.docx.md": "# c\n", "top/d.png.md": "# d\n"}, decline=True),
    "empty_world": _run({}, {}),
    "unresolved_world": _run({}, {}, unresolved=True),
    "unresolved_world_with_expected": _run({}, {}, unresolved=True, expected=lambda wd, si: (frozenset(), None)),
}
